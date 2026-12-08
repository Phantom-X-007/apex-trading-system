// W67-MAX (Lane B): SOLJITO-3 (minContextSlot same-slot simulation & drift/regression refusal),
// SOLJITO-4 (confirmed realized PnL risk ledger, async out-of-lock settlement & durable ENOTDIR-safe loss latch),
// SOLJITO-8 (positive LST residual dust allowed, negative LST drain refused, hard SOL floor, on-chain KLend fee > env refused),
// and dynamic multi-tier Jito tip auction calibrator (calibrateFlashArbTipLamports).
// Pure offline tests: throwaway SHA-256 seeds and in-memory fake RPC / Block Engine / Jupiter only (zero network).

import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import * as S from "../../sol_live_tx_signer.mjs";
import * as B from "../../jito_bundle_broadcaster.mjs";
import * as X from "../../sol_live_executor.mjs";
import { createBlockhashLeaderCache } from "../../blockhash_leader_cache.mjs";
import { loadRunnerConfig } from "../../sol_jito_runner.mjs";
import {
  FAKE_BLOCK_ENGINE_URL,
  FAKE_FALLBACK_RPC_URL,
  FAKE_JUPITER_BASE,
  FAKE_RPC_URL,
  createFakeSolanaNetwork,
  pubkeyFor,
  seedFor,
  tokenAccountData,
} from "../helpers/fake_solana_network.mjs";

const SOL = 1_000_000_000n;
const BORROW = 200n * SOL;
const FEE = X.BASE_SIGNATURE_FEE_LAMPORTS;
const MIN_PROFIT = 50_000n;

const SEED = seedFor("w67max-soljito348-operator");
const SIGNER = S.solanaSignerFromSeed(SEED);
const PAYER = SIGNER.publicKey;
const WSOL_ATA = S.getAssociatedTokenAddress({ owner: PAYER, mint: S.WSOL_MINT });
const JITOSOL = "J1toso1uCk3RLmjorhTtrVwY9HJ7X8V9yYac6Y7kGCPn";
const LST_ATA = S.getAssociatedTokenAddress({ owner: PAYER, mint: JITOSOL });
const POOL = pubkeyFor("w67max-orca-jitosol-pool");
const TIP = S.JITO_TIP_ACCOUNTS[2];
const U64_MAX = (1n << 64n) - 1n;

function tmp(t, prefix = "w67max-soljito-") {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), prefix));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return dir;
}

const tokenAcct = (mint, amount, owner = PAYER) => ({
  lamports: 2_039_280n,
  owner: S.SPL_TOKEN_PROGRAM_ID,
  data: tokenAccountData({ mint, owner, amount }),
});
const snap = (lamports) => ({ lamports, owner: S.SYSTEM_PROGRAM_ID, data: Buffer.alloc(0) });

function klendAccounts(extra = {}) {
  return {
    lendingMarket: X.KAMINO_MAIN_MARKET,
    lendingMarketAuthority: pubkeyFor("w67max-klend-lma"),
    reserve: pubkeyFor("w67max-klend-wsol-reserve"),
    reserveLiquidityMint: S.WSOL_MINT,
    reserveLiquiditySupply: pubkeyFor("w67max-klend-wsol-supply"),
    userLiquidity: WSOL_ATA,
    reserveLiquidityFeeReceiver: pubkeyFor("w67max-klend-wsol-fee"),
    ...extra,
  };
}

function orcaExactInIx({ amount, minOut, aToB = 1, src = WSOL_ATA, out = LST_ATA, payer = PAYER } = {}) {
  const args = Buffer.alloc(34);
  args.writeBigUInt64LE(amount, 0);
  args.writeBigUInt64LE(minOut, 8);
  args[32] = 1; // exact-in
  args[33] = aToB;
  const k = [S.SPL_TOKEN_PROGRAM_ID, payer, POOL, aToB ? src : out, pubkeyFor("w67max-va"), aToB ? out : src, pubkeyFor("w67max-vb")];
  return {
    programId: S.ORCA_WHIRLPOOL_PROGRAM_ID,
    keys: k.map((pubkey, i) => ({ pubkey, isSigner: i === 1, isWritable: i >= 2 })),
    data: Buffer.concat([S.anchorDiscriminator("swap"), args]),
  };
}

function twoHopArbInstructions({
  borrow = BORROW,
  leg1MinOut = BORROW,
  leg2In = BORROW,
  leg2MinOut = BORROW + 25_000n + FEE + MIN_PROFIT,
  tipLamports = 25_000n,
  tipAccount = TIP,
  payer = PAYER,
} = {}) {
  return S.composeFlashArbInstructions({
    payer,
    computeUnitLimit: 600_000n,
    computeUnitPriceMicroLamports: 0n,
    flashProvider: "klend",
    borrowLamports: borrow,
    klend: klendAccounts({ userLiquidity: S.getAssociatedTokenAddress({ owner: payer, mint: S.WSOL_MINT }) }),
    middleInstructions: [
      orcaExactInIx({ amount: borrow, minOut: leg1MinOut, aToB: 1, src: WSOL_ATA, out: LST_ATA, payer }),
      orcaExactInIx({ amount: leg2In, minOut: leg2MinOut, aToB: 0, src: LST_ATA, out: WSOL_ATA, payer }),
    ],
    tip: { account: tipAccount, lamports: tipLamports },
  });
}

function armedEnv(extra = {}) {
  return {
    SOL_JITO_LIVE_ARMED: "1",
    APEX_SOL_PRIVATE_KEY: JSON.stringify([...SEED, ...SIGNER.publicKeyBytes]),
    SOL_RPC_PRIMARY_URL: FAKE_RPC_URL,
    SOL_RPC_FALLBACK_URL: FAKE_FALLBACK_RPC_URL,
    SOL_JITO_BLOCK_ENGINE_REGIONS: "frankfurt",
    SOL_JITO_KLEND_FLASH_FEE_BPS: "0",
    ...extra,
  };
}

function makeFakeMainnet({ simulateOverride = null, ...rest } = {}) {
  const net = createFakeSolanaNetwork({
    simulate: (ctx) => {
      if (simulateOverride) return simulateOverride(ctx);
      const post = new Map(ctx.pre);
      const payer = ctx.pre.get(PAYER);
      const tipPaid = ctx.tx.message.compiledInstructions.at(-1).data.readBigUInt64LE(4);
      post.set(PAYER, { ...payer, lamports: payer.lamports - tipPaid - FEE });
      const prevWsol = ctx.pre.get(WSOL_ATA) ? ctx.pre.get(WSOL_ATA).data.readBigUInt64LE(64) : 0n;
      post.set(WSOL_ATA, tokenAcct(S.WSOL_MINT, prevWsol + tipPaid + FEE + 1_000_000n));
      return { post, unitsConsumed: 280_000 };
    },
    ...rest,
  });
  net.setAccount(PAYER, { lamports: 5n * SOL });
  net.setAccount(WSOL_ATA, tokenAcct(S.WSOL_MINT, 2n * SOL));
  return net;
}

function makeConfirmedTxResponse({
  payer = PAYER,
  wsolAta = WSOL_ATA,
  preSol = 5n * SOL,
  postSol = 5n * SOL - 30_000n,
  preWsol = 2n * SOL,
  postWsol = 2n * SOL + 1_030_000n,
  fee = 5_000n,
  err = null,
  slot = 310_000_110n,
  // The live risk ledger buckets a confirmed loss into the UTC day of its blockTime and compares it with today's UTC day.
  // This default was the fixed 1_796_515_200 (2026-12-06T00:00Z), so from 2026-12-07T00:00Z the SOLJITO-4 loss landed on
  // "yesterday", the daily cap never tripped, and the test failed on every branch. "Now" keeps the loss on today's ledger.
  blockTime = Math.floor(Date.now() / 1000),
  useJsonParsedKeys = false,
  useLoadedWritableWsol = false,
} = {}) {
  const staticKeys = useLoadedWritableWsol
    ? [useJsonParsedKeys ? { pubkey: payer, signer: true, writable: true } : payer]
    : [
        useJsonParsedKeys ? { pubkey: payer, signer: true, writable: true } : payer,
        useJsonParsedKeys ? { pubkey: wsolAta, signer: false, writable: true } : wsolAta,
      ];
  const wsolIdx = 1;
  return {
    slot: Number(slot),
    blockTime,
    transaction: {
      signatures: [S.base58Encode(crypto.randomBytes(64))],
      message: { accountKeys: staticKeys },
    },
    meta: {
      err,
      fee: Number(fee),
      preBalances: [Number(preSol), 2_039_280],
      postBalances: [Number(postSol), 2_039_280],
      preTokenBalances:
        preWsol === null
          ? []
          : [
              {
                accountIndex: wsolIdx,
                mint: S.WSOL_MINT,
                owner: payer,
                uiTokenAmount: { amount: preWsol.toString(), decimals: 9 },
              },
            ],
      postTokenBalances:
        postWsol === null
          ? []
          : [
              {
                accountIndex: wsolIdx,
                mint: S.WSOL_MINT,
                owner: payer,
                uiTokenAmount: { amount: postWsol.toString(), decimals: 9 },
              },
            ],
      ...(useLoadedWritableWsol ? { loadedAddresses: { writable: [wsolAta], readonly: [] } } : {}),
    },
  };
}

function wrapFetchWithRpcOverrides(net, { onGetMultipleAccounts = null, onSimulateTransaction = null, onGetTransaction = null } = {}) {
  return async (url, init = {}) => {
    if ((String(url) === FAKE_RPC_URL || String(url) === FAKE_FALLBACK_RPC_URL) && typeof init.body === "string") {
      const body = JSON.parse(init.body);
      if (body.method === "getTransaction" && onGetTransaction) {
        const result = await onGetTransaction(body.params, body);
        return new Response(JSON.stringify({ jsonrpc: "2.0", id: body.id, result }), {
          status: 200,
          headers: { "content-type": "application/json" },
        });
      }
      const res = await net.fetch(url, init);
      if (body.method === "getMultipleAccounts" && onGetMultipleAccounts) {
        const json = await res.json();
        const patched = await onGetMultipleAccounts(json, body.params);
        return new Response(JSON.stringify(patched), { status: 200, headers: { "content-type": "application/json" } });
      }
      if (body.method === "simulateTransaction" && onSimulateTransaction) {
        const json = await res.json();
        const patched = await onSimulateTransaction(json, body.params);
        return new Response(JSON.stringify(patched), { status: 200, headers: { "content-type": "application/json" } });
      }
      return res;
    }
    return net.fetch(url, init);
  };
}

async function makeBareExecutor(t, net, { fetchImpl = net.fetch, requireContextSlot = true, maxSimSlotLag = 2n, checkRiskGate = null, onLanded = null, onFailedOnchain = null } = {}) {
  const dir = tmp(t, "w67max-j-");
  const lockDir = tmp(t, "w67max-l-");
  const rpc = B.createLiveSolanaRpcClient({ rpcUrls: [FAKE_RPC_URL, FAKE_FALLBACK_RPC_URL], fetchImpl });
  const blockEngine = B.createJitoBlockEngineClient({ urls: [FAKE_BLOCK_ENGINE_URL], fetchImpl, ourSigner: PAYER });
  const gas = B.createSolGasTelemetry({ rpc, pubkey: PAYER });
  const cache = createBlockhashLeaderCache({ rpc, env: { SOL_JITO_LIVE_ARMED: "0" }, commitment: "confirmed" });
  const lock = B.acquireSolSignerLock({ pubkey: PAYER, dir: lockDir });
  t.after(() => lock.release());
  const journal = B.createPreSendJournal({ dir });
  const executor = B.createLiveBundleExecutor({
    armed: true,
    signer: SIGNER,
    signerLock: lock,
    rpc,
    blockEngine,
    journal,
    haltPaths: [],
    gas,
    blockhashSource: cache,
    requireContextSlot,
    maxSimSlotLag,
    checkRiskGate,
    onLanded,
    onFailedOnchain,
    pickTipAccount: () => TIP,
  });
  return { executor, journal, rpc, cache, dir };
}

function arbSub(intentKey = "w67max-intent-1", ix = {}) {
  const instructions = twoHopArbInstructions(ix);
  return {
    intentKey,
    layout: "flash_arb",
    simAddresses: X.writableAccountsOf(instructions),
    requiredLamports: 30_000n,
    guard: X.flashArbGuard({ payer: PAYER, wsolAta: WSOL_ATA, minProfitLamports: MIN_PROFIT }),
    buildInstructions: async () => ({
      instructions,
      addressLookupTables: [],
      expectedTip: { account: ix.tipAccount ?? TIP, lamports: ix.tipLamports ?? 25_000n },
    }),
  };
}

// =============================================================================
// 1. SOLJITO-3 — Same-Slot minContextSlot Simulation & Pre-State Consistency
// =============================================================================

test("SOLJITO-3: forwards pre-state context.slot as minContextSlot and allows same-slot or within maxSlotLag", async (t) => {
  const net = makeFakeMainnet({ slot: 310_000_500n });
  const seenSimParams = [];
  const fetchImpl = wrapFetchWithRpcOverrides(net, {
    onSimulateTransaction: (json, params) => {
      seenSimParams.push(params[1]);
      // +2 slots ahead of pre-state slot: exactly at maxSimSlotLag = 2 -> permitted
      json.result.context.slot = 310_000_502;
      return json;
    },
  });
  const ex = await makeBareExecutor(t, net, { fetchImpl, requireContextSlot: true, maxSimSlotLag: 2n });
  const res = await ex.executor.submit(arbSub("soljito3-ok"));
  assert.equal(res.ok, true, JSON.stringify(res));
  assert.equal(seenSimParams.length, 1);
  assert.equal(seenSimParams[0].minContextSlot, 310_000_500, "pre-state context.slot forwarded as minContextSlot");
  assert.equal(seenSimParams[0].sigVerify, true);
  assert.equal(seenSimParams[0].replaceRecentBlockhash, false);
  const entry = ex.journal.get(res.txSignature);
  assert.equal(entry.meta.preStateSlot, "310000500");
  assert.equal(entry.meta.simSlot, "310000502");

  // Also verify readAccountSnapshots preserves Array destructuring and exposes non-enumerable contextSlot.
  const snaps = await B.readAccountSnapshots(ex.rpc, [PAYER]);
  assert.equal(Array.isArray(snaps), true);
  assert.equal(snaps.length, 1);
  assert.equal(snaps.contextSlot, 310_000_500n);
});

test("SOLJITO-3: fails closed on sim slot regression (SIM_SLOT_REGRESSION) and excessive drift (SIM_SLOT_DRIFT)", async (t) => {
  // 1. Slot regression (simSlot < preStateSlot): refused even when requireContextSlot=false!
  for (const requireContextSlot of [true, false]) {
    const net = makeFakeMainnet({ slot: 310_000_500n });
    const fetchImpl = wrapFetchWithRpcOverrides(net, {
      onSimulateTransaction: (json) => {
        json.result.context.slot = 310_000_499;
        return json;
      },
    });
    const ex = await makeBareExecutor(t, net, { fetchImpl, requireContextSlot, maxSimSlotLag: 2n });
    const res = await ex.executor.submit(arbSub(`soljito3-reg-${requireContextSlot}`));
    assert.equal(res.ok, false);
    assert.equal(res.stage, "simulate");
    assert.equal(res.reason, "SIM_SLOT_REGRESSION");
    assert.equal(net.calls.sentBundles.length, 0);
    assert.equal(ex.journal.list().length, 0);
  }

  // 2. Slot drift exceeding maxSimSlotLag (310_000_503 - 310_000_500 = 3 > 2): refused with SIM_SLOT_DRIFT!
  const netDrift = makeFakeMainnet({ slot: 310_000_500n });
  const driftFetch = wrapFetchWithRpcOverrides(netDrift, {
    onSimulateTransaction: (json) => {
      json.result.context.slot = 310_000_503;
      return json;
    },
  });
  const exDrift = await makeBareExecutor(t, netDrift, { fetchImpl: driftFetch, requireContextSlot: true, maxSimSlotLag: 2n });
  const driftRes = await exDrift.executor.submit(arbSub("soljito3-drift"));
  assert.equal(driftRes.ok, false);
  assert.equal(driftRes.stage, "simulate");
  assert.equal(driftRes.reason, "SIM_SLOT_DRIFT");
  assert.equal(netDrift.calls.sentBundles.length, 0);
  assert.equal(exDrift.journal.list().length, 0);
});

test("SOLJITO-3: missing context.slot fails closed when requireContextSlot=true (default) and passes only when explicitly false", async (t) => {
  // Missing pre-state context.slot -> refused with PRESTATE_CONTEXT_SLOT_MISSING under default armed mode
  const netNoPre = makeFakeMainnet();
  const noPreFetch = wrapFetchWithRpcOverrides(netNoPre, {
    onGetMultipleAccounts: (json) => {
      delete json.result.context;
      return json;
    },
  });
  const exStrictPre = await makeBareExecutor(t, netNoPre, { fetchImpl: noPreFetch, requireContextSlot: true });
  const resPre = await exStrictPre.executor.submit(arbSub("soljito3-no-pre-slot"));
  assert.equal(resPre.ok, false);
  assert.equal(resPre.stage, "prestate");
  assert.equal(resPre.reason, "PRESTATE_CONTEXT_SLOT_MISSING");
  assert.equal(netNoPre.calls.sentBundles.length, 0);

  // Missing simulation context.slot -> refused with SIM_CONTEXT_SLOT_MISSING under default armed mode
  const netNoSim = makeFakeMainnet();
  const noSimFetch = wrapFetchWithRpcOverrides(netNoSim, {
    onSimulateTransaction: (json) => {
      delete json.result.context;
      return json;
    },
  });
  const exStrictSim = await makeBareExecutor(t, netNoSim, { fetchImpl: noSimFetch, requireContextSlot: true });
  const resSim = await exStrictSim.executor.submit(arbSub("soljito3-no-sim-slot"));
  assert.equal(resSim.ok, false);
  assert.equal(resSim.stage, "simulate");
  assert.equal(resSim.reason, "SIM_CONTEXT_SLOT_MISSING");
  assert.equal(netNoSim.calls.sentBundles.length, 0);

  // Explicit requireContextSlot=false allows legacy fake RPC mocks omitting context.slot
  const netLegacy = makeFakeMainnet();
  const legacyFetch = wrapFetchWithRpcOverrides(netLegacy, {
    onGetMultipleAccounts: (json) => {
      delete json.result.context;
      return json;
    },
    onSimulateTransaction: (json) => {
      delete json.result.context;
      return json;
    },
  });
  const exLegacy = await makeBareExecutor(t, netLegacy, { fetchImpl: legacyFetch, requireContextSlot: false });
  const resLegacy = await exLegacy.executor.submit(arbSub("soljito3-legacy-compat"));
  assert.equal(resLegacy.ok, true, JSON.stringify(resLegacy));
  assert.equal(netLegacy.calls.sentBundles.length, 1);
});

// =============================================================================
// 2. SOLJITO-4 — Confirmed Realized PnL Risk Ledger, Async Settlement & Durable Latch
// =============================================================================

test("SOLJITO-4: strictly read-only getTransaction reader never widens LIVE_RPC_METHODS and parses SOL+WSOL delta exactly", async () => {
  assert.equal(B.LIVE_RPC_METHODS.has("getTransaction"), false, "LIVE_RPC_METHODS must never be widened");
  assert.equal(B.LIVE_RPC_METHODS.has("sendTransaction"), false);
  assert.throws(() => X.createConfirmedTxSettlementReader({ rpcUrls: ["http://insecure.example"] }), RangeError);

  // Exact BigInt parsing across json, jsonParsed, v0 loadedAddresses, and failed-onchain txs
  const profitTx = makeConfirmedTxResponse({
    preSol: 5n * SOL,
    postSol: 5n * SOL - 30_000n,
    preWsol: 2n * SOL,
    postWsol: 2n * SOL + 280_000n,
    useJsonParsedKeys: true,
    useLoadedWritableWsol: true,
  });
  const parsedProfit = X.extractConfirmedPayerSolWsolDelta(profitTx, { payer: PAYER, wsolAta: WSOL_ATA });
  assert.equal(parsedProfit.ok, true);
  assert.equal(parsedProfit.solDeltaLamports, -30_000n);
  assert.equal(parsedProfit.wsolDeltaLamports, 280_000n);
  assert.equal(parsedProfit.realizedPnlLamports, 250_000n);
  assert.equal(parsedProfit.lossLamports, 0n);

  const failedTx = makeConfirmedTxResponse({
    preSol: 5n * SOL,
    postSol: 5n * SOL - 15_000n,
    preWsol: 2n * SOL,
    postWsol: 2n * SOL,
    fee: 15_000n,
    err: { InstructionError: [2, { Custom: 6017 }] },
  });
  const parsedFail = X.extractConfirmedPayerSolWsolDelta(failedTx, { payer: PAYER, wsolAta: WSOL_ATA });
  assert.equal(parsedFail.ok, true);
  assert.equal(parsedFail.solDeltaLamports, -15_000n);
  assert.equal(parsedFail.wsolDeltaLamports, 0n);
  assert.equal(parsedFail.realizedPnlLamports, -15_000n);
  assert.equal(parsedFail.lossLamports, 15_000n);
  assert.deepEqual(parsedFail.onchainErr, { InstructionError: [2, { Custom: 6017 }] });

  // Malformed metadata fails closed
  assert.equal(X.extractConfirmedPayerSolWsolDelta({ meta: null }, { payer: PAYER }).ok, false);
  assert.equal(X.extractConfirmedPayerSolWsolDelta({ transaction: { message: { accountKeys: [pubkeyFor("other")] } }, meta: { preBalances: [1], postBalances: [1] } }, { payer: PAYER }).reason, "PAYER_NOT_IN_TX");
});

test("SOLJITO-4: UTC-day loss cap, rolling 24h loss cap, and 5-consecutive-loss durable latch persist across restarts", (t) => {
  // 1. Daily UTC loss cap writes SOL_LIVE_LOSS_LATCH and fsynced sol_live_risk_ledger.jsonl
  const dirDaily = tmp(t, "w67max-daily-");
  let clock = Date.UTC(2026, 11, 6, 10, 0, 0);
  const ledgerDaily = X.createSolLiveRiskLedger({
    stateDir: dirDaily,
    dailyLossCapLamports: 100_000n,
    rolling24hLossCapLamports: 500_000n,
    maxConsecutiveLosses: 5,
    nowFn: () => clock,
  });
  const sig1 = S.base58Encode(crypto.randomBytes(64));
  const sig2 = S.base58Encode(crypto.randomBytes(64));
  let r = ledgerDaily.recordSettlement({ txSignature: sig1, outcome: "FAILED_ONCHAIN", solDeltaLamports: -60_000n, wsolDeltaLamports: 0n });
  assert.equal(r.ok, true);
  assert.equal(r.latched, false);
  assert.equal(fs.existsSync(ledgerDaily.latchPath), false);
  // Duplicate txSignature is idempotent (not double-counted)
  const dup = ledgerDaily.recordSettlement({ txSignature: sig1, outcome: "FAILED_ONCHAIN", solDeltaLamports: -60_000n, wsolDeltaLamports: 0n });
  assert.equal(dup.duplicate, true);
  assert.equal(dup.latched, false);
  // Second loss crosses 100_000n UTC-day cap -> writes durable latch
  r = ledgerDaily.recordSettlement({ txSignature: sig2, outcome: "FAILED_ONCHAIN", solDeltaLamports: -45_000n, wsolDeltaLamports: 0n });
  assert.equal(r.latched, true);
  assert.equal(r.latchReason, "DAILY_REALIZED_LOSS_CAP_EXCEEDED");
  assert.equal(fs.existsSync(ledgerDaily.latchPath), true);
  const lines = fs.readFileSync(ledgerDaily.ledgerPath, "utf8").trim().split("\n");
  assert.equal(lines.length, 2);
  assert.equal(JSON.parse(lines[1]).lossLamports, "45000");
  // Restarting a fresh risk ledger sees the durable latch on disk
  const reopenedDaily = X.createSolLiveRiskLedger({ stateDir: dirDaily, dailyLossCapLamports: 100_000n, rolling24hLossCapLamports: 500_000n, maxConsecutiveLosses: 5, nowFn: () => clock + 48 * 3600_000 });
  assert.equal(reopenedDaily.checkGate().ok, false);
  assert.equal(reopenedDaily.checkGate().reason, "DAILY_REALIZED_LOSS_CAP_EXCEEDED");

  // 2. Rolling 24h cap catches losses spanning UTC midnight within 24h
  const dirRoll = tmp(t, "w67max-roll-");
  let rollClock = Date.UTC(2026, 11, 5, 23, 0, 0);
  const ledgerRoll = X.createSolLiveRiskLedger({
    stateDir: dirRoll,
    dailyLossCapLamports: 200_000n,
    rolling24hLossCapLamports: 250_000n,
    maxConsecutiveLosses: 10,
    nowFn: () => rollClock,
  });
  ledgerRoll.recordSettlement({ txSignature: S.base58Encode(crypto.randomBytes(64)), outcome: "FAILED_ONCHAIN", solDeltaLamports: -150_000n, wsolDeltaLamports: 0n });
  assert.equal(ledgerRoll.checkGate().ok, true);
  rollClock = Date.UTC(2026, 11, 6, 1, 0, 0); // next UTC day, only 2 hours later -> inside 24h rolling window!
  const rollRes = ledgerRoll.recordSettlement({ txSignature: S.base58Encode(crypto.randomBytes(64)), outcome: "FAILED_ONCHAIN", solDeltaLamports: -120_000n, wsolDeltaLamports: 0n });
  assert.equal(rollRes.latched, true);
  assert.equal(rollRes.latchReason, "ROLLING_24H_LOSS_CAP_EXCEEDED");
  assert.equal(fs.existsSync(ledgerRoll.latchPath), true);

  // 3. Consecutive on-chain loss streak (default 5): 4 losses stay open, 1 win resets streak, 5 losses latch!
  const dirStreak = tmp(t, "w67max-streak-");
  let streakClock = Date.UTC(2026, 11, 6, 12, 0, 0);
  const ledgerStreak = X.createSolLiveRiskLedger({
    stateDir: dirStreak,
    dailyLossCapLamports: 10n * SOL,
    rolling24hLossCapLamports: 20n * SOL,
    nowFn: () => streakClock,
  });
  assert.equal(ledgerStreak.maxConsecutiveLosses, 5, "default consecutive loss cap is 5");
  for (let i = 0; i < 4; i += 1) {
    streakClock += 1_000;
    const step = ledgerStreak.recordSettlement({ txSignature: S.base58Encode(crypto.randomBytes(64)), outcome: "FAILED_ONCHAIN", solDeltaLamports: -5_000n, slot: 1000 + i });
    assert.equal(step.latched, false, `loss #${i + 1} must not trip 5-loss latch`);
  }
  // Profitable landed trade resets consecutive loss streak to 0
  streakClock += 1_000;
  const win = ledgerStreak.recordSettlement({ txSignature: S.base58Encode(crypto.randomBytes(64)), outcome: "LANDED", solDeltaLamports: -20_000n, wsolDeltaLamports: 120_000n, slot: 1010 });
  assert.equal(win.latched, false);
  assert.equal(win.metrics.consecutiveLosses, 0);
  // 5 consecutive losses now latch on the 5th
  for (let i = 0; i < 5; i += 1) {
    streakClock += 1_000;
    const step = ledgerStreak.recordSettlement({ txSignature: S.base58Encode(crypto.randomBytes(64)), outcome: "FAILED_ONCHAIN", solDeltaLamports: -5_000n, slot: 1020 + i });
    assert.equal(step.latched, i === 4);
    if (i === 4) assert.equal(step.latchReason, "CONSECUTIVE_ONCHAIN_LOSSES_EXCEEDED");
  }
  assert.equal(fs.existsSync(ledgerStreak.latchPath), true);
});

test("SOLJITO-4: POSIX ENOTDIR / EACCES / write errors fail closed via lstatSync (never swallow errors as ENOENT)", (t) => {
  // 1. Mocked POSIX ENOTDIR on lstatSync -> probeLossLatch MUST return latched=true
  const enotdirFs = {
    lstatSync: () => {
      throw Object.assign(new Error("not a directory"), { code: "ENOTDIR" });
    },
  };
  const p1 = X.probeLossLatch("/tmp/file-not-dir/SOL_LIVE_LOSS_LATCH", { fsImpl: enotdirFs });
  assert.equal(p1.latched, true);
  assert.equal(p1.reason, "SOL_LIVE_LOSS_LATCH_UNREADABLE_ENOTDIR");

  // 2. Real-disk regular file used as stateDir -> probeLossLatch fails closed on both POSIX and Windows!
  const parent = tmp(t, "w67max-enotdir-");
  const regularFileAsStateDir = path.join(parent, "not_a_dir");
  fs.writeFileSync(regularFileAsStateDir, "blocking-file");
  const pReal = X.probeLossLatch(path.join(regularFileAsStateDir, X.LOSS_LATCH_FILENAME));
  assert.equal(pReal.latched, true);
  assert.equal(pReal.reason, "SOL_LIVE_LOSS_LATCH_UNREADABLE_ENOTDIR");

  // 3. EACCES on lstatSync -> fails closed
  const eaccesFs = {
    lstatSync: () => {
      throw Object.assign(new Error("permission denied"), { code: "EACCES" });
    },
  };
  const p2 = X.probeLossLatch("/restricted/SOL_LIVE_LOSS_LATCH", { fsImpl: eaccesFs });
  assert.equal(p2.latched, true);
  assert.equal(p2.reason, "SOL_LIVE_LOSS_LATCH_UNREADABLE_EACCES");

  // 4. ENOENT with valid parent dir -> not latched
  const pOk = X.probeLossLatch(path.join(parent, X.LOSS_LATCH_FILENAME));
  assert.equal(pOk.latched, false);
  assert.equal(pOk.reason, "OK");

  // 5. Write error (ENOSPC) while writing durable ledger / latch fails closed in-memory immediately
  const dir = tmp(t, "w67max-write-err-");
  const failWriteFs = {
    lstatSync: (...a) => fs.lstatSync(...a),
    readFileSync: (...a) => fs.readFileSync(...a),
    mkdirSync: (...a) => fs.mkdirSync(...a),
    openSync: () => {
      throw Object.assign(new Error("no space left on device"), { code: "ENOSPC" });
    },
    rmSync: (...a) => fs.rmSync(...a),
  };
  const ledger = X.createSolLiveRiskLedger({ stateDir: dir, fsImpl: failWriteFs });
  const rec = ledger.recordSettlement({ txSignature: S.base58Encode(crypto.randomBytes(64)), outcome: "FAILED_ONCHAIN", solDeltaLamports: -5_000n });
  assert.equal(rec.ok, false);
  assert.equal(rec.latched, true);
  assert.match(rec.latchReason, /RISK_LEDGER_WRITE_FAILED_ENOSPC|LOSS_LATCH_WRITE_FAILED_ENOSPC/);
  assert.equal(ledger.checkGate().ok, false);
});

test("SOLJITO-4 (P1-1): a single FAILED_ONCHAIN tx still triggers ONCHAIN_FAILURE_LATCHED even when checkRiskGate is active; LANDED net-losing txs independently trip SOLJITO-4 caps", async (t) => {
  // Part A: Single FAILED_ONCHAIN tx immediately blocks the next non-reduce-only entry with ONCHAIN_FAILURE_LATCHED
  // (checkRiskGate is strictly additive to journal.recentFailedOnchain(), never replacing it!).
  const stateDir = tmp(t, "w67max-p11-fail-");
  const lockDir = tmp(t, "w67max-p11-lock-");
  const net = makeFakeMainnet();
  const txMap = new Map();
  const fetchImpl = wrapFetchWithRpcOverrides(net, {
    onGetTransaction: async (params) => txMap.get(params[0]) ?? null,
  });
  const cfg = loadRunnerConfig({ SOL_JITO_LIVE_ARMED: "0" }, { stateDir });
  const rt = await X.createSolLiveRuntime({
    env: armedEnv({ SOL_JITO_DAILY_LOSS_LAMPORTS: String(5n * SOL), SOL_JITO_MAX_CONSECUTIVE_LOSSES: "5" }),
    cfg,
    fetchImpl,
    signerLockDir: lockDir,
    haltPaths: [],
  });
  t.after(() => rt.release());

  const makeCand = (id) => ({
    kind: "SOL_LST_CLMM_ARB",
    opportunityId: id,
    executable: true,
    netProfitLamports: 1_000_000n,
    borrowSolLamports: BORROW,
    jito: { optimalTipLamports: 25_000n },
    execution: {
      flashProvider: "klend",
      borrowLamports: BORROW.toString(),
      klend: klendAccounts({ userLiquidity: undefined }),
      middleInstructions: [
        orcaExactInIx({ amount: BORROW, minOut: BORROW, aToB: 1, src: WSOL_ATA, out: LST_ATA }),
        orcaExactInIx({ amount: BORROW, minOut: BORROW + 25_000n + FEE + MIN_PROFIT, aToB: 0, src: LST_ATA, out: WSOL_ATA }),
      ],
      addressLookupTableAddresses: [],
    },
  });

  const c1 = await rt.runCycle({ candidates: [makeCand("p11-fail-1")], jitoConfig: { minProfitLamports: MIN_PROFIT } });
  assert.equal(c1.results[0].status, "SENT");
  const sig1 = c1.results[0].txSignature;
  // Tiny 5,000-lamport on-chain revert (well below 5 SOL daily cap & 5-loss streak) MUST still trip ONCHAIN_FAILURE_LATCHED!
  txMap.set(sig1, makeConfirmedTxResponse({ preSol: 5n * SOL, postSol: 5n * SOL - 5_000n, preWsol: 2n * SOL, postWsol: 2n * SOL, fee: 5_000n, err: { InstructionError: [2, "Custom"] } }));
  net.land(sig1, { err: { InstructionError: [2, "Custom"] }, confirmationStatus: "confirmed" });
  await rt.executor.reconcile();
  await rt.flushSettlements();

  const bundlesBefore = net.calls.sentBundles.length;
  const c2 = await rt.runCycle({ candidates: [makeCand("p11-fail-2")], jitoConfig: { minProfitLamports: MIN_PROFIT } });
  assert.equal(c2.results[0].status, "REFUSED");
  assert.equal(c2.results[0].stage, "journal");
  assert.equal(c2.results[0].reason, "ONCHAIN_FAILURE_LATCHED");
  assert.equal(net.calls.sentBundles.length, bundlesBefore, "no second entry sent after 1 on-chain failure");
  rt.release();

  // Part B: Confirmed LANDED (status=ok, net-negative SOL+WSOL delta) txs are independently caught by SOLJITO-4
  // daily cap / rolling 24h cap / 5-consecutive-loss durable latch across restarts!
  const stateDirLanded = tmp(t, "w67max-p11-landed-");
  const lockDirLanded = tmp(t, "w67max-p11-landed-lock-");
  const net2 = makeFakeMainnet();
  const txMap2 = new Map();
  const fetch2 = wrapFetchWithRpcOverrides(net2, {
    onGetTransaction: async (params) => txMap2.get(params[0]) ?? null,
  });
  const cfg2 = loadRunnerConfig({ SOL_JITO_LIVE_ARMED: "0" }, { stateDir: stateDirLanded });
  const rt2 = await X.createSolLiveRuntime({
    env: armedEnv({ SOL_JITO_DAILY_LOSS_LAMPORTS: "500000000", SOL_JITO_ROLLING_LOSS_LAMPORTS: "1000000000", SOL_JITO_MAX_CONSECUTIVE_LOSSES: "3" }),
    cfg: cfg2,
    fetchImpl: fetch2,
    signerLockDir: lockDirLanded,
    haltPaths: [],
  });
  t.after(() => rt2.release());

  for (let i = 1; i <= 3; i += 1) {
    net2.state.blockhash = S.base58Encode(crypto.createHash("sha256").update(`w67max-p11-bh-${i}`).digest());
    await rt2.cache.refreshBlockhash();
    const c = await rt2.runCycle({ candidates: [makeCand(`p11-landed-loss-${i}`)], jitoConfig: { minProfitLamports: MIN_PROFIT } });
    assert.equal(c.results[0].status, "SENT", `losing landed tx #${i} sent before 3-streak cap: ${c.results[0].reason}`);
    const sig = c.results[0].txSignature;
    // Landed with err=null, yet realized SOL+WSOL delta is -20,000 lamports (slipped / negative net)
    txMap2.set(sig, makeConfirmedTxResponse({ preSol: 5n * SOL, postSol: 5n * SOL - 30_000n, preWsol: 2n * SOL, postWsol: 2n * SOL + 10_000n, fee: 5_000n, err: null, slot: 310_000_200n + BigInt(i) }));
    net2.land(sig, { err: null, confirmationStatus: "confirmed" });
    await rt2.executor.reconcile();
    await rt2.flushSettlements();
  }
  assert.equal(fs.existsSync(rt2.riskLedger.latchPath), true, "3 consecutive losing LANDED txs wrote durable SOL_LIVE_LOSS_LATCH");
  const cBlocked = await rt2.runCycle({ candidates: [makeCand("p11-landed-loss-4")], jitoConfig: { minProfitLamports: MIN_PROFIT } });
  assert.equal(cBlocked.results[0].status, "REFUSED");
  assert.equal(cBlocked.results[0].stage, "risk_latch");
  assert.equal(cBlocked.results[0].reason, "CONSECUTIVE_ONCHAIN_LOSSES_EXCEEDED");
  rt2.release();

  // Restarting a fresh armed runtime against the latched stateDir fails closed at preflight!
  await assert.rejects(
    () => X.createSolLiveRuntime({ env: armedEnv(), cfg: cfg2, fetchImpl: fetch2, signerLockDir: lockDirLanded, haltPaths: [] }),
    (err) => err instanceof B.LiveExecutionRefusal && err.code === "ARMED_PREFLIGHT_REFUSED" && /CONSECUTIVE_ONCHAIN_LOSSES_EXCEEDED/.test(err.message),
  );
});

test("SOLJITO-4 (P1-2): unread/pending/errored/malformed settlement blocks new entries (RISK_LEDGER_UNREAD_SETTLEMENT), never blocks reduceOnly or serialize(), and resumes cleanly after confirmed profit", async (t) => {
  const stateDir = tmp(t, "w67max-p12-");
  const lockDir = tmp(t, "w67max-p12-lock-");
  const net = makeFakeMainnet();
  let mode = "DEFER";
  let releaseGetTx = null;
  let getTxCalls = 0;
  let txPayload = null;
  const fetchImpl = wrapFetchWithRpcOverrides(net, {
    onGetTransaction: async () => {
      getTxCalls += 1;
      if (mode === "DEFER") {
        await new Promise((resolve) => {
          releaseGetTx = resolve;
        });
        return txPayload;
      }
      if (mode === "NOT_FOUND") return null;
      if (mode === "RPC_ERROR") throw new Error("simulated archival rpc timeout");
      if (mode === "MALFORMED") return { slot: 310_000_110, transaction: { message: { accountKeys: [PAYER] } }, meta: { err: null } }; // TX_BALANCES_MISSING
      return txPayload;
    },
  });
  const cfg = loadRunnerConfig({ SOL_JITO_LIVE_ARMED: "0" }, { stateDir });
  const rt = await X.createSolLiveRuntime({
    env: armedEnv({ SOL_JITO_DAILY_LOSS_LAMPORTS: "10000", SOL_JITO_MAX_CONSECUTIVE_LOSSES: "5" }),
    cfg,
    fetchImpl,
    signerLockDir: lockDir,
    haltPaths: [],
  });
  t.after(() => rt.release());

  const makeCand = (id) => ({
    kind: "SOL_LST_CLMM_ARB",
    opportunityId: id,
    executable: true,
    netProfitLamports: 1_000_000n,
    borrowSolLamports: BORROW,
    jito: { optimalTipLamports: 25_000n },
    execution: {
      flashProvider: "klend",
      borrowLamports: BORROW.toString(),
      klend: klendAccounts({ userLiquidity: undefined }),
      middleInstructions: [
        orcaExactInIx({ amount: BORROW, minOut: BORROW, aToB: 1, src: WSOL_ATA, out: LST_ATA }),
        orcaExactInIx({ amount: BORROW, minOut: BORROW + 25_000n + FEE + MIN_PROFIT, aToB: 0, src: LST_ATA, out: WSOL_ATA }),
      ],
      addressLookupTableAddresses: [],
    },
  });

  // 1. Cycle 1 sends tx1; tx1 lands on-chain, reconcile kicks off SLOW getTransaction outside serialize().
  const c1 = await rt.runCycle({ candidates: [makeCand("p12-slot-1")], jitoConfig: { minProfitLamports: MIN_PROFIT } });
  assert.equal(c1.results[0].status, "SENT");
  const sig1 = c1.results[0].txSignature;
  net.land(sig1, { err: null, confirmationStatus: "confirmed" });

  // 2. While getTransaction is still in-flight (DEFER), new entry slot-2 is refused immediately (0ms wait!)
  //    with RISK_LEDGER_UNREAD_SETTLEMENT, and reduceOnly is NOT blocked by slow getTransaction!
  const c2 = await rt.runCycle({ candidates: [makeCand("p12-slot-2")], jitoConfig: { minProfitLamports: MIN_PROFIT } });
  assert.equal(getTxCalls, 1);
  assert.equal(typeof releaseGetTx, "function", "getTransaction is STILL pending when cycle 2 returned (async outside serialize())");
  assert.equal(c2.results[0].status, "REFUSED");
  assert.equal(c2.results[0].stage, "risk_latch");
  assert.equal(c2.results[0].reason, "RISK_LEDGER_UNREAD_SETTLEMENT");
  assert.equal(rt.statusFields().live.riskLedger.unreadSettlements, 1);
  assert.equal(rt.statusFields().live.riskLedger.pendingSettlements, 1);

  // Risk reduction (reduceOnly: true) MUST proceed without waiting on the in-flight getTransaction!
  // The reduce-only tx must differ in bytes from cycle 1's tx: the runtime picks 1 of 8 Jito tip accounts at random, and
  // when it picked TIP the two were byte-identical, so ed25519 gave the same signature and the journal (correctly) refused
  // the second as ALREADY_JOURNALED. That failed this test 1 run in 8. A 1-lamport-higher tip keeps the two distinct.
  const reduceRes = await rt.executor.submit({
    ...arbSub("p12-reduce-only-during-slow-gettx", { tipLamports: 25_001n, leg2MinOut: BORROW + 25_001n + FEE + MIN_PROFIT }),
    reduceOnly: true,
  });
  assert.equal(reduceRes.ok, true, "reduceOnly bypasses unread-settlement gate and runs outside settlement wait");
  assert.equal(typeof releaseGetTx, "function", "getTransaction was still pending while reduceOnly completed");
  // Expire the reduceOnly bundle cleanly so it doesn't add a 2nd unsettled LANDED entry
  net.state.finalizedBlockHeight = net.state.lastValidBlockHeight + 1n;
  await rt.executor.reconcile();
  net.state.blockHeight = net.state.lastValidBlockHeight + 40n;
  net.state.lastValidBlockHeight = net.state.blockHeight + 200n;
  net.state.blockhash = S.base58Encode(crypto.createHash("sha256").update("w67max-p12-bh2").digest());
  await rt.cache.refreshBlockhash();

  // Resolve deferred getTransaction with NOT_FOUND (null) -> entry STILL unsettled -> STILL refused!
  txPayload = null;
  releaseGetTx();
  await rt.flushSettlements();
  mode = "NOT_FOUND";
  const cNotFound = await rt.runCycle({ candidates: [makeCand("p12-slot-nf")], jitoConfig: { minProfitLamports: MIN_PROFIT } });
  await rt.flushSettlements();
  assert.equal(cNotFound.results[0].status, "REFUSED");
  assert.equal(cNotFound.results[0].reason, "RISK_LEDGER_UNREAD_SETTLEMENT");

  // 3. RPC_ERROR -> STILL refused!
  mode = "RPC_ERROR";
  const cRpcErr = await rt.runCycle({ candidates: [makeCand("p12-slot-err")], jitoConfig: { minProfitLamports: MIN_PROFIT } });
  await rt.flushSettlements();
  assert.equal(cRpcErr.results[0].status, "REFUSED");
  assert.equal(cRpcErr.results[0].reason, "RISK_LEDGER_UNREAD_SETTLEMENT");

  // 4. MALFORMED (TX_BALANCES_MISSING) -> STILL refused!
  mode = "MALFORMED";
  const cMalformed = await rt.runCycle({ candidates: [makeCand("p12-slot-mal")], jitoConfig: { minProfitLamports: MIN_PROFIT } });
  await rt.flushSettlements();
  assert.equal(cMalformed.results[0].status, "REFUSED");
  assert.equal(cMalformed.results[0].reason, "RISK_LEDGER_UNREAD_SETTLEMENT");
  assert.equal(fs.existsSync(rt.riskLedger.latchPath), false, "transient unread settlement does not permanently trip loss latch");

  // 5. Now getTransaction returns a confirmed PROFITABLE delta -> ledger settles -> new entry RESUMES cleanly!
  mode = "FOUND";
  txPayload = makeConfirmedTxResponse({ preSol: 5n * SOL, postSol: 5n * SOL - 30_000n, preWsol: 2n * SOL, postWsol: 2n * SOL + 530_000n, fee: 5_000n, err: null, slot: 310_000_110n });
  await rt.runCycle({ candidates: [], jitoConfig: { minProfitLamports: MIN_PROFIT } });
  await rt.flushSettlements();
  assert.equal(rt.riskLedger.hasSettled(sig1), true);
  assert.equal(rt.statusFields().live.riskLedger.unreadSettlements, 0);

  const cResumed = await rt.runCycle({ candidates: [makeCand("p12-slot-resumed")], jitoConfig: { minProfitLamports: MIN_PROFIT } });
  assert.equal(cResumed.results[0].status, "SENT", "trading resumes cleanly after confirmed winning settlement");
  const sig2 = cResumed.results[0].txSignature;

  // 6. Now sig2 lands with a confirmed net LOSS (-15,000 >= 10,000 daily cap) -> durable latch engages & persists across restarts!
  txPayload = makeConfirmedTxResponse({ preSol: 5n * SOL, postSol: 5n * SOL - 30_000n, preWsol: 2n * SOL, postWsol: 2n * SOL + 15_000n, fee: 5_000n, err: null, slot: 310_000_111n });
  net.land(sig2, { err: null, confirmationStatus: "confirmed" });
  await rt.executor.reconcile();
  await rt.flushSettlements();
  assert.equal(fs.existsSync(rt.riskLedger.latchPath), true, "durable SOL_LIVE_LOSS_LATCH written after confirmed loss");
  const cLatched = await rt.runCycle({ candidates: [makeCand("p12-slot-after-latch")], jitoConfig: { minProfitLamports: MIN_PROFIT } });
  assert.equal(cLatched.results[0].status, "REFUSED");
  assert.equal(cLatched.results[0].stage, "risk_latch");
  assert.equal(cLatched.results[0].reason, "DAILY_REALIZED_LOSS_CAP_EXCEEDED");

  rt.release();
  await assert.rejects(
    () => X.createSolLiveRuntime({ env: armedEnv(), cfg, fetchImpl, signerLockDir: lockDir, haltPaths: [] }),
    (err) => err instanceof B.LiveExecutionRefusal && err.code === "ARMED_PREFLIGHT_REFUSED" && /DAILY_REALIZED_LOSS_CAP_EXCEEDED/.test(err.message),
  );
});

test("SOLJITO-4 (P2-2): corrupt slot in risk ledger fails closed cleanly as RISK_LEDGER_CORRUPT and sort order is strictly transitive across mixed slotted/slotless rows", (t) => {
  // 1. Corrupt slot values on disk must mark RISK_LEDGER_CORRUPT and NEVER throw inside checkGate()
  for (const badSlot of ["not-a-number", "-5", "01", "1.5", true, {}]) {
    const dir = tmp(t, "w67max-badslot-");
    const row = {
      schema: X.RISK_LEDGER_SCHEMA,
      txSignature: S.base58Encode(crypto.randomBytes(64)),
      intentKey: "bad-slot",
      outcome: "LANDED",
      slot: badSlot,
      tsMs: Date.UTC(2026, 11, 6, 10, 0, 0),
      recordedAtMs: Date.UTC(2026, 11, 6, 10, 0, 0),
      feeLamports: "5000",
      solDeltaLamports: "-5000",
      wsolDeltaLamports: "100000",
      realizedPnlLamports: "95000",
      lossLamports: "0",
    };
    fs.writeFileSync(path.join(dir, X.RISK_LEDGER_FILENAME), `${JSON.stringify(row)}\n`, "utf8");
    const ledger = X.createSolLiveRiskLedger({ stateDir: dir });
    const gate = ledger.checkGate();
    assert.equal(gate.ok, false, `badSlot=${JSON.stringify(badSlot)} must fail closed`);
    assert.equal(gate.latched, true);
    assert.equal(gate.reason, "RISK_LEDGER_CORRUPT");
  }

  // 2. Mixed slotted + slotless rows: verify deterministic total order regardless of insertion permutation
  //    (eliminates the non-transitive A(slot=100,ts=2000) < C(slot=200,ts=1000) < B(slot=null,ts=1500) < A cycle!).
  const t0 = Date.UTC(2026, 11, 6, 12, 0, 0);
  const items = [
    { label: "A", slot: 100n, blockTimeMs: t0 + 2_000, pnl: -10_000n },
    { label: "B", slot: null, blockTimeMs: t0 + 1_500, pnl: 50_000n },
    { label: "C", slot: 200n, blockTimeMs: t0 + 1_000, pnl: -10_000n },
  ];
  const permutations = [
    [0, 1, 2], [0, 2, 1], [1, 0, 2], [1, 2, 0], [2, 0, 1], [2, 1, 0],
  ];
  const streaks = new Set();
  for (const perm of permutations) {
    const dir = tmp(t, "w67max-perm-");
    const ledger = X.createSolLiveRiskLedger({ stateDir: dir, nowFn: () => t0 + 5_000 });
    for (const idx of perm) {
      const it = items[idx];
      ledger.recordSettlement({
        txSignature: S.base58Encode(crypto.randomBytes(64)),
        outcome: "LANDED",
        solDeltaLamports: it.pnl,
        wsolDeltaLamports: 0n,
        slot: it.slot,
        blockTimeMs: it.blockTimeMs,
      });
    }
    // Total lexicographic order (hasSlot, slot, tsMs, seq): B(hasSlot=0) < A(slot=100) < C(slot=200) -> trailing 2 losses in ALL 6 permutations!
    streaks.add(ledger.checkGate().metrics.consecutiveLosses);
  }
  assert.deepEqual([...streaks], [2], "strict total order yields identical streak across all 6 insertion permutations");
});

// =============================================================================
// 3. SOLJITO-8 — Residual LST Dust Valuation & On-Chain KLend Fee Verification
// =============================================================================

test("SOLJITO-8: positive LST residual dust allowed, unliquidated LST dust never credited to SOL floor, negative LST drain refused", () => {
  const tip = 25_000n;
  const required = BORROW + tip + FEE + MIN_PROFIT;

  // 1. Signer profit floor: leg 2 swaps slightly less than leg 1 minOut (leaving 500 units guaranteed LST dust) while
  //    strictly returning >= required WSOL -> ACCEPTED, with nonWsolResidualFloorUnits reported.
  const ixsWithDust = twoHopArbInstructions({
    borrow: BORROW,
    leg1MinOut: 185_000_000_000n,
    leg2In: 184_999_999_500n, // 500 units residual LST dust
    leg2MinOut: required,
    tipLamports: tip,
  });
  const floorRes = S.assertFlashArbProfitFloor(ixsWithDust, { payer: PAYER, requiredOutLamports: required });
  assert.equal(floorRes.minOutLamports, required);
  assert.equal(floorRes.nonWsolResidualFloorUnits[LST_ATA], 500n);

  // 2. Signer profit floor: leg 2 tries to spend 1 unit MORE LST than leg 1 minOut (draining pre-existing LST) -> REFUSED!
  const ixsOverSpendLst = twoHopArbInstructions({
    borrow: BORROW,
    leg1MinOut: 185_000_000_000n,
    leg2In: 185_000_000_001n,
    leg2MinOut: required,
    tipLamports: tip,
  });
  assert.throws(
    () => S.assertFlashArbProfitFloor(ixsOverSpendLst, { payer: PAYER, requiredOutLamports: required }),
    (err) => err.code === "PROFIT_FLOOR_UNVERIFIABLE",
  );

  // 3. Guard: positive LST residual dust in EXISTING LST ATA + hard WSOL+SOL net >= minProfit -> ACCEPTED!
  const guard = X.flashArbGuard({ payer: PAYER, wsolAta: WSOL_ATA, minProfitLamports: MIN_PROFIT });
  const watchIx = { programId: S.ORCA_WHIRLPOOL_PROGRAM_ID, keys: [{ pubkey: LST_ATA, isSigner: false, isWritable: true }], data: Buffer.alloc(0) };
  const makeArgs = ({ wsolPostDelta, lstPre, lstPost }) => ({
    addresses: [PAYER, WSOL_ATA, LST_ATA],
    pre: [snap(5n * SOL), tokenAcct(S.WSOL_MINT, SOL), lstPre === null ? null : tokenAcct(JITOSOL, lstPre)],
    post: [snap(5n * SOL - tip - FEE), tokenAcct(S.WSOL_MINT, SOL + wsolPostDelta), lstPost === null ? null : tokenAcct(JITOSOL, lstPost)],
    signed: { analysis: { priorityFeeLamports: 0n } },
    plan: { instructions: [watchIx] },
  });

  const okExistingDust = guard(makeArgs({ wsolPostDelta: tip + FEE + MIN_PROFIT, lstPre: 10_000n, lstPost: 10_500n }));
  assert.equal(okExistingDust.ok, true, okExistingDust.reason);
  assert.equal(okExistingDust.summary.netLamports, MIN_PROFIT.toString());
  assert.deepEqual(okExistingDust.nonWsolResiduals, [{ account: LST_ATA, mint: JITOSOL, residualUnits: "500" }]);

  // 4. Guard: positive LST residual dust in NEWLY CREATED LST ATA (pre === null) -> ACCEPTED!
  const okNewAtaDust = guard(makeArgs({ wsolPostDelta: tip + FEE + MIN_PROFIT, lstPre: null, lstPost: 750n }));
  assert.equal(okNewAtaDust.ok, true, okNewAtaDust.reason);
  assert.deepEqual(okNewAtaDust.nonWsolResiduals, [{ account: LST_ATA, mint: JITOSOL, residualUnits: "750" }]);

  // 5. Guard: HUGE positive LST dust (+10 SOL of JitoSOL) MUST NEVER rescue a bundle whose hard SOL+WSOL net is 1 lamport short!
  const refusedDustCantSubsidize = guard(makeArgs({ wsolPostDelta: tip + FEE + MIN_PROFIT - 1n, lstPre: 10_000n, lstPost: 10_000n + 10n * SOL }));
  assert.equal(refusedDustCantSubsidize.ok, false);
  assert.match(refusedDustCantSubsidize.reason, /^NET_BELOW_MIN_PROFIT/);

  // 6. Guard: negative LST drain (-1 unit in payer's LST ATA) is STRICTLY REFUSED even with huge WSOL profit!
  const refusedNegativeLst = guard(makeArgs({ wsolPostDelta: 5n * SOL, lstPre: 10_000n, lstPost: 9_999n }));
  assert.equal(refusedNegativeLst.ok, false);
  assert.match(refusedNegativeLst.reason, /^PAYER_TOKEN_DECREASE/);
});

test("SOLJITO-8: on-chain KLend expectedFlashFeeBps / flashLoanFeeSf > SOL_JITO_KLEND_FLASH_FEE_BPS refuses with KLEND_FLASH_FEE_EXCEEDS_CONFIG", async (t) => {
  const tip = 25_000n;
  const oneBpSf = S.KLEND_FRACTION_ONE / 10_000n; // <= 1.00 bp -> ceil = 1 bp
  const twoBpSf = (2n * S.KLEND_FRACTION_ONE) / 10_000n; // <= 2.00 bp -> ceil = 2 bp
  const overOneBpSf = oneBpSf + 1n; // strictly > 1.00 bp -> ceil = 2 bp (proves ceiling rounding!)

  // Pure verifier & flashArbRequiredOut
  assert.equal(X.verifyKlendFlashFeeBps({ flashFeeBps: "1", expectedFlashFeeBps: 1n }).ok, true);
  assert.equal(X.verifyKlendFlashFeeBps({ flashFeeBps: "1", onchainFlashLoanFeeSf: oneBpSf }).ok, true);
  assert.equal(X.verifyKlendFlashFeeBps({ flashFeeBps: "1", onchainFlashLoanFeeSf: overOneBpSf }).reason, "KLEND_FLASH_FEE_EXCEEDS_CONFIG");
  assert.equal(X.verifyKlendFlashFeeBps({ flashFeeBps: "1", expectedFlashFeeBps: 2n }).reason, "KLEND_FLASH_FEE_EXCEEDS_CONFIG");
  assert.equal(X.verifyKlendFlashFeeBps({ flashFeeBps: "1", onchainFlashLoanFeeSf: twoBpSf }).reason, "KLEND_FLASH_FEE_EXCEEDS_CONFIG");
  assert.equal(X.verifyKlendFlashFeeBps({ flashFeeBps: "1", onchainFlashLoanFeeSf: U64_MAX }).reason, "KLEND_FLASH_LOAN_DISABLED");

  const reqFail = X.flashArbRequiredOut({
    borrowLamports: BORROW,
    flashFeeBps: "0",
    expectedFlashFeeBps: 1n,
    tipLamports: tip,
    computeUnitLimit: 600_000n,
    microLamportsPerCu: 0n,
    minProfitLamports: MIN_PROFIT,
  });
  assert.equal(reqFail.ok, false);
  assert.equal(reqFail.reason, "KLEND_FLASH_FEE_EXCEEDS_CONFIG");

  // assertFlashArbProfitFloor direct check
  const required = BORROW + tip + FEE + MIN_PROFIT;
  const ixs = twoHopArbInstructions({ leg2MinOut: required, tipLamports: tip });
  assert.throws(
    () => S.assertFlashArbProfitFloor(ixs, { payer: PAYER, requiredOutLamports: required, flashFeeBps: "1", expectedFlashFeeBps: 2n }),
    (err) => err.code === "KLEND_FLASH_FEE_EXCEEDS_CONFIG",
  );
  assert.throws(
    () => S.assertFlashArbProfitFloor(ixs, { payer: PAYER, requiredOutLamports: required, flashFeeBps: "0", onchainFlashLoanFeeSf: oneBpSf }),
    (err) => err.code === "KLEND_FLASH_FEE_EXCEEDS_CONFIG",
  );
  assert.throws(
    () => S.assertFlashArbProfitFloor(ixs, { payer: PAYER, requiredOutLamports: required, flashFeeBps: "1", onchainFlashLoanFeeSf: U64_MAX }),
    (err) => err.code === "KLEND_FLASH_LOAN_DISABLED",
  );

  // resolveSolExecution refuses statically AND via live async klendFlashFeeReader during armed runCycle (nothing signed or sent)
  const candStaticFeeExceed = {
    kind: "SOL_LST_CLMM_ARB",
    opportunityId: "klend-fee-exceed-static",
    executable: true,
    borrowSolLamports: BORROW,
    netProfitLamports: 1_000_000n,
    expectedFlashFeeBps: 2n,
    jito: { optimalTipLamports: tip },
    execution: {
      flashProvider: "klend",
      borrowLamports: BORROW.toString(),
      klend: klendAccounts({ userLiquidity: undefined }),
      middleInstructions: [
        orcaExactInIx({ amount: BORROW, minOut: BORROW, aToB: 1, src: WSOL_ATA, out: LST_ATA }),
        orcaExactInIx({ amount: BORROW, minOut: required, aToB: 0, src: LST_ATA, out: WSOL_ATA }),
      ],
    },
  };
  const resolved = X.resolveSolExecution(candStaticFeeExceed, { cfg: { flashFeeBps: "1", minProfitLamports: MIN_PROFIT } });
  assert.equal(resolved.ok, false);
  assert.equal(resolved.reason, "KLEND_FLASH_FEE_EXCEEDS_CONFIG");

  // Armed runCycle with async klendFlashFeeReader discovering on-chain fee jumped from 1 bp -> 2 bp
  const net = makeFakeMainnet();
  const cfg = loadRunnerConfig({ SOL_JITO_LIVE_ARMED: "0" }, { stateDir: tmp(t) });
  const rt = await X.createSolLiveRuntime({
    env: armedEnv({ SOL_JITO_KLEND_FLASH_FEE_BPS: "1" }),
    cfg,
    fetchImpl: net.fetch,
    signerLockDir: tmp(t),
    haltPaths: [],
    klendFlashFeeReader: async () => ({ expectedFlashFeeBps: 2n, flashLoanFeeSf: twoBpSf }),
  });
  t.after(() => rt.release());
  const candLive = { ...candStaticFeeExceed, opportunityId: "klend-fee-exceed-live", expectedFlashFeeBps: undefined };
  const cycle = await rt.runCycle({ candidates: [candLive], jitoConfig: { minProfitLamports: MIN_PROFIT } });
  assert.equal(cycle.results[0].status, "REFUSED");
  assert.equal(cycle.results[0].stage, "build");
  assert.equal(cycle.results[0].reason, "KLEND_FLASH_FEE_EXCEEDS_CONFIG");
  assert.equal(cycle.results[0].txSignature, null);
  assert.equal(net.calls.sentBundles.length, 0);

  // P2-1: Configured klendFlashFeeReader returning {} / null / omitting flashLoanFeeSf (with no verified candidate sf)
  // MUST fail closed with KLEND_FEE_TELEMETRY_MISSING instead of silently skipping verification!
  for (const emptyReply of [{}, null, { expectedFlashFeeBps: 1n }]) {
    const netEmpty = makeFakeMainnet();
    const rtEmpty = await X.createSolLiveRuntime({
      env: armedEnv({ SOL_JITO_KLEND_FLASH_FEE_BPS: "1" }),
      cfg: loadRunnerConfig({ SOL_JITO_LIVE_ARMED: "0" }, { stateDir: tmp(t) }),
      fetchImpl: netEmpty.fetch,
      signerLockDir: tmp(t),
      haltPaths: [],
      klendFlashFeeReader: async () => emptyReply,
    });
    t.after(() => rtEmpty.release());
    const cycleEmpty = await rtEmpty.runCycle({ candidates: [candLive], jitoConfig: { minProfitLamports: MIN_PROFIT } });
    assert.equal(cycleEmpty.results[0].status, "REFUSED", `empty/missing flashLoanFeeSf reply must fail closed: ${cycleEmpty.results[0].reason}`);
    assert.equal(cycleEmpty.results[0].stage, "build");
    assert.equal(cycleEmpty.results[0].reason, "KLEND_FEE_TELEMETRY_MISSING");
    assert.equal(cycleEmpty.results[0].txSignature, null);
    assert.equal(netEmpty.calls.sentBundles.length, 0);
  }
});

// =============================================================================
// 4. Dynamic Multi-Tier Jito Tip Auction Calibrator (calibrateFlashArbTipLamports)
// =============================================================================

test("Dynamic Jito tip calibrator: thin/medium/fat/whale tiers, hard profit floor, cap enforcement, and global monotonicity", () => {
  const baseCfg = {
    minNetProfitLamports: 50_000n,
    tipFloorP50Lamports: 15_000n, // P50 * 1.15 = 17_250n
    tipFloorP75Lamports: 60_000n,
    tipFloorP95Lamports: 250_000n,
    targetShareBps: 5_000n, // 50% of surplus
    maxTipLamports: 2_000_000_000n, // 2 SOL cap
  };

  // 1. Refusal when gross cannot clear minNetProfitLamports + staticMinTip (50_000 + 1_000 = 51_000)
  for (const gross of [-10_000n, 0n, 50_000n, 50_999n]) {
    const r = X.calibrateFlashArbTipLamports({ ...baseCfg, grossProfitBeforeTipLamports: gross });
    assert.equal(r.ok, false, `gross=${gross} must refuse`);
    assert.equal(r.tipLamports, 0n);
    assert.equal(r.reason, "PROFIT_BELOW_MIN_NET_AND_TIP");
  }

  // 2. Micro-thin edge (gross = 51_000n -> surplus = 1_000n): only when forced by staticMinTip = 1_000n does tip take 100% of surplus
  const micro = X.calibrateFlashArbTipLamports({ ...baseCfg, grossProfitBeforeTipLamports: 51_000n });
  assert.equal(micro.ok, true);
  assert.equal(micro.tipLamports, 1_000n);
  assert.equal(micro.netProfitAfterTipLamports, 50_000n);

  // 3. Thin edge below 2*P50*1.15 (surplus = 17_250n -> gross = 67_250n). W68 PR #748 P1-3: the P50*1.15 tier floor
  //    (17_250n) now lifts the bid above the 50% target share (8_625n), but only up to maxTipShareBps (75% = 12_937n) of the
  //    surplus, never 100% of a thin surplus; the bid is marked belowFloor.
  const thinCapped = X.calibrateFlashArbTipLamports({ ...baseCfg, grossProfitBeforeTipLamports: 67_250n });
  assert.equal(thinCapped.ok, true);
  assert.equal(thinCapped.tier, "THIN_SHARE_CAPPED");
  assert.equal(thinCapped.tipLamports, 12_937n);
  assert.equal(thinCapped.netProfitAfterTipLamports, 54_313n);
  assert.equal(thinCapped.belowFloor, true);
  assert.ok(thinCapped.effectiveShareBps <= 7_500n);

  // 3b. Thin edge clearing P50 * 1.15 (surplus = 34_500n -> gross = 84_500n). W68 PR #748 P1-3: the tier floor interpolates
  //     P50*1.15 -> P75 (17_250 + 42_750 * 17_250 / 102_750 = 24_427n), above the 50% share (17_250n), within 75% (25_875n).
  const thin = X.calibrateFlashArbTipLamports({ ...baseCfg, grossProfitBeforeTipLamports: 84_500n });
  assert.equal(thin.ok, true);
  assert.equal(thin.tier, "THIN_TO_P75");
  assert.equal(thin.tipLamports, 24_427n);
  assert.equal(thin.netProfitAfterTipLamports, 60_073n);
  assert.equal(thin.belowFloor, false);

  // 4. Medium edge (surplus = 2 * P75 = 120_000n -> gross = 170_000n): steps smoothly up to P75 = 60_000n
  const medium = X.calibrateFlashArbTipLamports({ ...baseCfg, grossProfitBeforeTipLamports: 170_000n });
  assert.equal(medium.ok, true);
  assert.equal(medium.tipLamports, 60_000n);
  assert.equal(medium.netProfitAfterTipLamports, 110_000n);

  // 5. High competitive edge (surplus = 2 * P95 = 500_000n -> gross = 550_000n): steps smoothly up to P95 = 250_000n
  const high = X.calibrateFlashArbTipLamports({ ...baseCfg, grossProfitBeforeTipLamports: 550_000n });
  assert.equal(high.ok, true);
  assert.equal(high.tipLamports, 250_000n);
  assert.equal(high.netProfitAfterTipLamports, 300_000n);

  // 6. Fat 100 bps arb on 200 SOL borrow (gross = 2 SOL): bids 50% of surplus (~1 SOL)
  const fat = X.calibrateFlashArbTipLamports({ ...baseCfg, grossProfitBeforeTipLamports: 2n * SOL });
  assert.equal(fat.ok, true);
  assert.equal(fat.tier, "WHALE_SHARE");
  assert.equal(fat.tipLamports, ((2n * SOL - 50_000n) * 5_000n) / 10_000n);
  assert.ok(fat.netProfitAfterTipLamports > SOL);

  // 7. Whale 500 bps arb on 200 SOL borrow (gross = 10 SOL): capped at maxTipLamports = 2 SOL
  const whale = X.calibrateFlashArbTipLamports({ ...baseCfg, grossProfitBeforeTipLamports: 10n * SOL });
  assert.equal(whale.ok, true);
  assert.equal(whale.tier, "MAX_TIP_CAPPED");
  assert.equal(whale.tipLamports, 2n * SOL);
  assert.equal(whale.netProfitAfterTipLamports, 8n * SOL);

  // 8. Non-monotonic tip curve & invalid inputs fail closed
  assert.equal(
    X.calibrateFlashArbTipLamports({ ...baseCfg, grossProfitBeforeTipLamports: SOL, tipFloorP50Lamports: 100_000n, tipFloorP75Lamports: 50_000n }).reason,
    "INVALID_TIP_FLOOR_CURVE",
  );
  assert.equal(
    X.calibrateFlashArbTipLamports({ ...baseCfg, grossProfitBeforeTipLamports: SOL, minNetProfitLamports: 0n }).reason,
    "INVALID_TIP_INPUT",
  );
  assert.equal(
    X.calibrateFlashArbTipLamports({ ...baseCfg, grossProfitBeforeTipLamports: Number.NaN }).reason,
    "INVALID_TIP_INPUT",
  );

  // 9. Monotonicity & invariant sweep across 250 profit points (51_000 lamports -> 20 SOL)
  let prevTip = 0n;
  const grid = [
    51_000n, 55_000n, 60_000n, 67_250n, 80_000n, 100_000n, 140_000n, 170_000n, 250_000n, 350_000n,
    550_000n, 1_000_000n, 5_000_000n, 50_000_000n, 500_000_000n, 2n * SOL, 5n * SOL, 20n * SOL,
  ];
  for (let i = 0; i < 240; i += 1) grid.push(51_000n + BigInt(i) * 3_500n);
  grid.sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));
  for (const gross of grid) {
    const r = X.calibrateFlashArbTipLamports({ ...baseCfg, grossProfitBeforeTipLamports: gross });
    assert.equal(r.ok, true, `gross=${gross}`);
    assert.ok(r.tipLamports >= prevTip, `tip must be monotonically non-decreasing at gross=${gross} (${r.tipLamports} < ${prevTip})`);
    assert.ok(r.tipLamports >= 1_000n && r.tipLamports <= baseCfg.maxTipLamports);
    const surplus = gross - baseCfg.minNetProfitLamports;
    // PR #748 P1-3: a tier floor may lift the bid past the target share, never past maxTipShareBps (default 75%) of surplus.
    const shareLimit = (surplus * 7_500n) / 10_000n;
    const maxAllowedByShare = shareLimit > 1_000n ? shareLimit : 1_000n;
    assert.ok(r.tipLamports <= maxAllowedByShare, `tip ${r.tipLamports} must not exceed max(minTip, maxTipShare) ${maxAllowedByShare}`);
    assert.equal(r.netProfitAfterTipLamports, gross - r.tipLamports);
    assert.ok(r.netProfitAfterTipLamports >= baseCfg.minNetProfitLamports && r.netProfitAfterTipLamports > 0n);
    prevTip = r.tipLamports;
  }

  // 10. Integration with resolveSolExecution when candidate provides grossProfitBeforeTipLamports (no pre-baked optimalTipLamports)
  const candDynamic = {
    kind: "SOL_LST_CLMM_ARB",
    opportunityId: "dynamic-tip-whale",
    executable: true,
    borrowSolLamports: BORROW,
    grossProfitBeforeTipLamports: 1n * SOL,
    execution: {
      flashProvider: "klend",
      borrowLamports: BORROW.toString(),
      klend: klendAccounts({ userLiquidity: undefined }),
      middleInstructions: [
        orcaExactInIx({ amount: BORROW, minOut: BORROW, aToB: 1, src: WSOL_ATA, out: LST_ATA }),
        orcaExactInIx({ amount: BORROW, minOut: BORROW + SOL, aToB: 0, src: LST_ATA, out: WSOL_ATA }),
      ],
    },
  };
  const plan = X.resolveSolExecution(candDynamic, {
    cfg: {
      flashFeeBps: "0",
      minProfitLamports: MIN_PROFIT,
      tipFloorP50Lamports: 15_000n,
      tipFloorP75Lamports: 60_000n,
      tipFloorP95Lamports: 250_000n,
      targetShareBps: 5_000n,
      maxTipLamports: 2n * SOL,
    },
  });
  assert.equal(plan.ok, true, plan.reason);
  assert.equal(plan.tipLamports, ((SOL - MIN_PROFIT) * 5_000n) / 10_000n);
  assert.equal(plan.tipCalibration.tier, "WHALE_SHARE");

  // Unprofitable candidate (cannot clear minProfit + staticMinTip) refused cleanly before build
  const candTooThin = { ...candDynamic, opportunityId: "dynamic-tip-thin-refuse", grossProfitBeforeTipLamports: MIN_PROFIT + 500n };
  const refusedPlan = X.resolveSolExecution(candTooThin, { cfg: { flashFeeBps: "0", minProfitLamports: MIN_PROFIT } });
  assert.equal(refusedPlan.ok, false);
  assert.equal(refusedPlan.reason, "PROFIT_BELOW_MIN_NET_AND_TIP");
});

test("E2E SOLJITO-3 + SOLJITO-8 + dynamic tip: 2-hop Jupiter WSOL->JitoSOL->WSOL with positive LST rounding dust sends cleanly", async (t) => {
  const quotes = [];
  const ro = (pubkey) => ({ pubkey, isSigner: false, isWritable: false });
  const jupiter = {
    quote(q) {
      const amount = BigInt(q.amount);
      const out = q.inputMint === S.WSOL_MINT ? amount : (amount * 10_060n) / 10_000n; // +60 bps leg-2 edge
      const r = {
        inputMint: q.inputMint,
        outputMint: q.outputMint,
        inAmount: String(amount),
        outAmount: String(out),
        swapMode: "ExactIn",
        platformFee: null,
        contextSlot: 310_000_100, // Jupiter's priced-at slot (W68 #766: required on 2-hop legs)
        otherAmountThreshold: String((out * (10_000n - BigInt(q.slippageBps))) / 10_000n),
        slippageBps: Number(q.slippageBps),
        routePlan: [{ swapInfo: { ammKey: POOL, label: "Whirlpool", inputMint: q.inputMint, outputMint: q.outputMint }, percent: 100 }],
      };
      quotes.push(r);
      return r;
    },
    swapInstructions({ quoteResponse: q }) {
      const tail = Buffer.alloc(19);
      tail.writeBigUInt64LE(BigInt(q.inAmount), 0);
      tail.writeBigUInt64LE(BigInt(q.outAmount), 8);
      tail.writeUInt16LE(q.slippageBps, 16);
      const ata = (mint) => S.getAssociatedTokenAddress({ owner: PAYER, mint });
      const accounts = [
        ro(S.SPL_TOKEN_PROGRAM_ID),
        { pubkey: PAYER, isSigner: true, isWritable: false },
        { pubkey: ata(q.inputMint), isSigner: false, isWritable: true },
        { pubkey: ata(q.outputMint), isSigner: false, isWritable: true },
        ro(S.JUPITER_V6_PROGRAM_ID),
        ro(q.outputMint),
        ro(S.JUPITER_V6_PROGRAM_ID),
        ro(pubkeyFor("w67max-jup-event-auth")),
        ro(S.JUPITER_V6_PROGRAM_ID),
        { pubkey: POOL, isSigner: false, isWritable: true },
      ];
      const data = Buffer.concat([S.anchorDiscriminator("route"), Buffer.from([1, 0, 0, 0, 17, 1, 100, 0, 1]), tail]).toString("base64");
      return { swapInstruction: { programId: S.JUPITER_V6_PROGRAM_ID, accounts, data }, setupInstructions: [], addressLookupTableAddresses: [] };
    },
  };
  const net = createFakeSolanaNetwork({
    slot: 310_001_000n,
    jupiter,
    simulate: (ctx) => {
      const [q1, q2] = quotes.slice(-2);
      const post = new Map(ctx.pre);
      const tipPaid = ctx.tx.message.compiledInstructions.at(-1).data.readBigUInt64LE(4);
      post.set(PAYER, { ...ctx.pre.get(PAYER), lamports: ctx.pre.get(PAYER).lamports - tipPaid - FEE });
      const prevWsol = ctx.pre.get(WSOL_ATA).data.readBigUInt64LE(64);
      post.set(WSOL_ATA, tokenAcct(S.WSOL_MINT, prevWsol + BigInt(q2.outAmount) - BORROW));
      // Leg 1 fills at quoted outAmount while leg 2 only spends leg1.minOutAmount -> leaves positive JitoSOL dust!
      const prevLst = ctx.pre.get(LST_ATA).data.readBigUInt64LE(64);
      const lstDust = BigInt(q1.outAmount) - BigInt(q2.inAmount);
      assert.ok(lstDust > 0n, "fixture produces positive LST rounding residual");
      post.set(LST_ATA, tokenAcct(JITOSOL, prevLst + lstDust));
      return { post, unitsConsumed: 320_000 };
    },
  });
  net.setAccount(PAYER, { lamports: 5n * SOL });
  net.setAccount(WSOL_ATA, tokenAcct(S.WSOL_MINT, 2n * SOL));
  net.setAccount(LST_ATA, tokenAcct(JITOSOL, 10_000n));

  const env = armedEnv({
    SOL_JITO_JUPITER_API_URL: FAKE_JUPITER_BASE,
    SOL_JITO_KLEND_LENDING_MARKET_AUTHORITY: pubkeyFor("w67max-klend-lma"),
    SOL_JITO_KLEND_WSOL_RESERVE: pubkeyFor("w67max-klend-wsol-reserve"),
    SOL_JITO_KLEND_WSOL_LIQUIDITY_SUPPLY: pubkeyFor("w67max-klend-wsol-supply"),
    SOL_JITO_KLEND_WSOL_FEE_RECEIVER: pubkeyFor("w67max-klend-wsol-fee"),
    SOL_JITO_KLEND_FLASH_FEE_BPS: "1",
    SOL_JITO_LIVE_SLIPPAGE_BPS: "30",
  });
  const rt = await X.createSolLiveRuntime({
    env,
    cfg: loadRunnerConfig({ SOL_JITO_LIVE_ARMED: "0" }, { stateDir: tmp(t) }),
    fetchImpl: net.fetch,
    signerLockDir: tmp(t),
    haltPaths: [],
    klendFlashFeeReader: async () => ({ expectedFlashFeeBps: 1n, flashLoanFeeSf: S.KLEND_FRACTION_ONE / 10_000n }),
  });
  t.after(() => rt.release());

  const cand = {
    kind: "SOL_LST_CLMM_ARB",
    opportunityId: "w67max-e2e-2hop-dust",
    executable: true,
    lstMint: JITOSOL,
    dexVenue: "orca_whirlpool",
    direction: "CLMM_BUY_LST_SANCTUM_UNSTAKE",
    borrowSolLamports: BORROW,
    grossProfitBeforeTipLamports: 100_000_000n,
    netProfitLamports: 50_000_000n,
  };
  const res = await rt.runCycle({ candidates: [cand], jitoConfig: { minProfitLamports: MIN_PROFIT, microLamportsPerCu: 0n } });
  assert.equal(res.results[0].status, "SENT", JSON.stringify(res.results[0]));
  assert.equal(net.calls.sentBundles.length, 1);
  const simCall = net.calls.rpc.find((c) => c.method === "simulateTransaction");
  assert.equal(simCall.params[1].minContextSlot, 310_001_000);
});
