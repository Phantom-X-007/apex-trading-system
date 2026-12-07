// W68 (lane-b): execution-time flash-borrow re-size for live-producer candidates. The executor re-quotes the round trip at a
// bounded set of sizes inside [range.min, min(range.max, 50 SOL cap, live KLend liquidity)] and borrows the size with the best
// net after flash fee, tip and tx fee; every floor still applies at the chosen size. Throwaway keypairs, fake network only.

import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import * as S from "../../sol_live_tx_signer.mjs";
import * as X from "../../sol_live_executor.mjs";
import { POOL_SNAPSHOT_SCHEMA } from "../../live_opportunity_producer.mjs";
import { createSnapshotKlendFlashFeeReader, loadRunnerConfig } from "../../sol_jito_runner.mjs";
import { FAKE_FALLBACK_RPC_URL, FAKE_JUPITER_BASE, FAKE_RPC_URL, createFakeSolanaNetwork, pubkeyFor, tokenAccountData } from "../helpers/fake_solana_network.mjs";

const SEED = crypto.createHash("sha256").update("w68-flash-resize-throwaway-seed").digest();
const SIGNER = S.solanaSignerFromSeed(SEED);
const PAYER = SIGNER.publicKey;
const WSOL_ATA = S.getAssociatedTokenAddress({ owner: PAYER, mint: S.WSOL_MINT });
const JITOSOL = "J1toso1uCk3RLmjorhTtrVwY9HJ7X8V9yYac6Y7kGCPn";
const POOL = pubkeyFor("w68-resize-orca-pool");
const SOL = 1_000_000_000n;
const FEE = 5_000n;
const MIN_PROFIT = 50_000n;
const TIP = 60_000n;
const PRODUCER_BORROW = 10n * SOL;
const RANGE = Object.freeze({ min: 1n * SOL, max: 50n * SOL, step: 10_000_000n });
const ENV = {
  SOL_JITO_KLEND_LENDING_MARKET_AUTHORITY: pubkeyFor("klend-lma"),
  SOL_JITO_KLEND_WSOL_RESERVE: pubkeyFor("klend-wsol-reserve"),
  SOL_JITO_KLEND_WSOL_LIQUIDITY_SUPPLY: pubkeyFor("klend-wsol-supply"),
  SOL_JITO_KLEND_WSOL_FEE_RECEIVER: pubkeyFor("klend-wsol-fee"),
};

/**
 * Fake Jupiter: WSOL -> LST is 1:1; LST -> WSOL pays `edgeBp` minus a quadratic impact `a^2 / impactK` (impactK = null:
 * linear). With 30 bp slippage on leg 1 and edge 100 bp the execution-time optimum sits near 0.0035 * impactK.
 */
function fakeJupiter({ edgeBp = 100n, impactK = null } = {}) {
  const ro = (pubkey) => ({ pubkey, isSigner: false, isWritable: false });
  return {
    quote(q) {
      const a = BigInt(q.amount);
      const out = q.inputMint === S.WSOL_MINT ? a : (a * (10_000n + edgeBp)) / 10_000n - (impactK === null ? 0n : (a * a) / impactK);
      return { inputMint: q.inputMint, outputMint: q.outputMint, inAmount: String(a), outAmount: String(out), swapMode: "ExactIn", platformFee: null, contextSlot: 310_000_100,
        otherAmountThreshold: String((out * (10_000n - BigInt(q.slippageBps))) / 10_000n), slippageBps: Number(q.slippageBps),
        routePlan: [{ swapInfo: { ammKey: POOL, label: "Whirlpool", inputMint: q.inputMint, outputMint: q.outputMint }, percent: 100 }] };
    },
    swapInstructions({ quoteResponse: q }) {
      const tail = Buffer.alloc(19);
      tail.writeBigUInt64LE(BigInt(q.inAmount), 0);
      tail.writeBigUInt64LE(BigInt(q.outAmount), 8);
      tail.writeUInt16LE(q.slippageBps, 16);
      const ata = (mint) => S.getAssociatedTokenAddress({ owner: PAYER, mint });
      const accounts = [ro(S.SPL_TOKEN_PROGRAM_ID), { pubkey: PAYER, isSigner: true, isWritable: false }, { pubkey: ata(q.inputMint), isSigner: false, isWritable: true },
        { pubkey: ata(q.outputMint), isSigner: false, isWritable: true }, ro(S.JUPITER_V6_PROGRAM_ID), ro(q.outputMint), ro(S.JUPITER_V6_PROGRAM_ID),
        ro(pubkeyFor("w68-jup-event-authority")), ro(S.JUPITER_V6_PROGRAM_ID), { pubkey: POOL, isSigner: false, isWritable: true }];
      const data = Buffer.concat([S.anchorDiscriminator("route"), Buffer.from([1, 0, 0, 0, 17, 1, 100, 0, 1]), tail]).toString("base64");
      return { swapInstruction: { programId: S.JUPITER_V6_PROGRAM_ID, accounts, data }, setupInstructions: [], addressLookupTableAddresses: [] };
    },
  };
}

const candidate = (extra = {}) => ({
  kind: "SOL_LST_CLMM_ARB", opportunityId: `w68-resize-${crypto.randomUUID().slice(0, 8)}`, executable: true, lstMint: JITOSOL, dexVenue: "orca_whirlpool",
  direction: "CLMM_BUY_LST_SANCTUM_UNSTAKE", borrowSolLamports: PRODUCER_BORROW, netProfitLamports: 1n, jito: { optimalTipLamports: TIP },
  producer: { borrowRange: { ...RANGE } }, ...extra,
});

/** Decoded economics of a built / sent instruction list: the KLend borrow and the final Jupiter leg's quoted out / min-out. */
function economics(ixs) {
  const borrowIx = ixs.find((ix) => ix.programId === S.KLEND_PROGRAM_ID);
  const swap = ixs.filter((ix) => ix.programId === S.JUPITER_V6_PROGRAM_ID).at(-1);
  const d = Buffer.from(swap.data);
  const t = d.length - 19;
  const out = d.readBigUInt64LE(t + 8);
  return { borrow: Buffer.from(borrowIx.data).readBigUInt64LE(8), out, minOut: (out * (10_000n - BigInt(d.readUInt16LE(t + 16)))) / 10_000n,
    mfi: ixs.some((ix) => ix.programId === S.MARGINFI_PROGRAM_ID) };
}

/** Live KLend fee + liquidity read (a re-size needs the live liquidity bound; without it the producer's size is kept). */
const liquidityReader = (lamports = 100n * SOL) => async () => ({ flashLoanFeeSf: 0n, availableLiquidityLamports: lamports });

/** resolveSolExecution(...).build() on the fake Jupiter (no signing, no network beyond the in-memory fake). */
async function buildPlan({ cand = candidate(), jup = fakeJupiter({ impactK: 7_000_000_000_000n }), cfg = {} } = {}) {
  const net = createFakeSolanaNetwork({ jupiter: jup });
  const jupiter = X.createJupiterSwapClient({ baseUrl: FAKE_JUPITER_BASE, fetchImpl: net.fetch });
  const plan = X.resolveSolExecution(cand, {
    rpc: null, jupiter, klendWsol: X.readKlendWsolReserveConfig(ENV),
    cfg: { minProfitLamports: MIN_PROFIT, flashFeeBps: "0", slippageBps: 30n, microLamportsPerCu: 0n, klendFlashFeeReader: liquidityReader(), ...cfg },
  });
  assert.equal(plan.ok, true, String(plan.reason));
  const built = await plan.build({ payer: PAYER, tipAccount: S.JITO_TIP_ACCOUNTS[0] });
  const quotes = net.calls.jupiter.filter((c) => c.path.endsWith("/quote")).length;
  return { built, plan, quotes, eco: economics(built.instructions) };
}

const gainAt = (borrow, { edgeBp = 100n, impactK = 7_000_000_000_000n } = {}) => {
  const lst = (borrow * 9_970n) / 10_000n; // leg-1 minimum out at 30 bp slippage feeds leg 2
  return (lst * (10_000n + edgeBp)) / 10_000n - (impactK === null ? 0n : (lst * lst) / impactK) - borrow;
};

test("resizeFlashBorrow: two parallel waves find the moved optimum within maxEvaluations; infeasible sizes never win", async () => {
  const seen = [];
  const evaluate = async (b) => {
    seen.push(b);
    return { score: gainAt(b) };
  };
  const r = await X.resizeFlashBorrow({ producerBorrow: PRODUCER_BORROW, lo: RANGE.min, hi: RANGE.max, step: RANGE.step, evaluate, nowFn: () => 0 });
  assert.equal(r.reason, "RESIZED");
  assert.ok(seen.length <= X.DEFAULT_RESIZE_MAX_EVALUATIONS, `${seen.length} evaluations`);
  assert.ok(r.borrowLamports > 20n * SOL && r.borrowLamports < 30n * SOL, `chose ${r.borrowLamports}`);
  assert.equal(r.borrowLamports % RANGE.step, 0n, "on the 0.01 SOL grid");
  assert.ok(gainAt(r.borrowLamports) > gainAt(PRODUCER_BORROW), "better than the producer's size");
  assert.ok(r.waves <= 2, `${r.waves} waves`);
  // Every size infeasible (null / a size-local "no route" 4xx): nothing is chosen and no legs come back.
  const none = await X.resizeFlashBorrow({ producerBorrow: PRODUCER_BORROW, lo: RANGE.min, hi: RANGE.max, step: RANGE.step, nowFn: () => 0,
    evaluate: async (b) => { if (b === PRODUCER_BORROW) return null; throw Object.assign(new Error("no route"), { code: "JUPITER_HTTP_400" }); } });
  assert.deepEqual([none.borrowLamports, none.reason, none.resized, none.result], [PRODUCER_BORROW, "RESIZE_NO_FEASIBLE_SIZE", false, null]);
  // A feasible producer size wins ties.
  const flat = await X.resizeFlashBorrow({ producerBorrow: PRODUCER_BORROW, lo: RANGE.min, hi: RANGE.max, step: RANGE.step, nowFn: () => 0, evaluate: async () => ({ score: 7n }) });
  assert.deepEqual([flat.borrowLamports, flat.reason], [PRODUCER_BORROW, "PRODUCER_SIZE_BEST"]);
});

test("re-size at build: the execution-time quote moves the optimum, the borrow follows it and the floor holds at that size", async () => {
  const { built, quotes, eco } = await buildPlan();
  assert.equal(built.sizing.reason, "RESIZED");
  assert.equal(built.sizing.producerBorrowLamports, PRODUCER_BORROW);
  assert.equal(eco.borrow, built.sizing.borrowLamports, "the KLend borrow carries the chosen size");
  assert.ok(eco.borrow > 20n * SOL && eco.borrow <= 30n * SOL, `borrow ${eco.borrow}`);
  assert.ok(gainAt(eco.borrow) > gainAt(PRODUCER_BORROW), "net at the chosen size beats the producer's size");
  assert.ok(quotes <= 2 * X.DEFAULT_RESIZE_MAX_EVALUATIONS, `${quotes} Jupiter quotes`);
  // Floor at the chosen size: worst-case final leg covers borrow + tip + fee + min profit (flash fee 0 bp here).
  assert.ok(eco.minOut >= eco.borrow + TIP + FEE + MIN_PROFIT);
  assert.equal(eco.mfi, false, "KLend stays the only flash source");
  // The same instructions pass the signer's independent floor check at the chosen size, and one lamport more fails it.
  const required = eco.borrow + TIP + FEE + MIN_PROFIT;
  assert.doesNotThrow(() => S.assertFlashArbProfitFloor(built.instructions, { payer: PAYER, requiredOutLamports: required, flashFeeBps: "0" }));
  assert.throws(() => S.assertFlashArbProfitFloor(built.instructions, { payer: PAYER, requiredOutLamports: eco.minOut + 1n, flashFeeBps: "0" }));
});

test("budget spent after wave 1 -> no second wave and no re-quote; re-size off / no producer range -> unchanged", async () => {
  let clock = 0;
  const slow = await buildPlan({ cfg: { resizeNowFn: () => (clock += 400) } });
  assert.equal(slow.built.sizing.waves, 1, "wave 2 skipped once the budget is spent");
  assert.ok(slow.quotes <= 8, `${slow.quotes} quotes (one wave of round trips)`);
  assert.ok(gainAt(slow.eco.borrow) >= gainAt(PRODUCER_BORROW), "wave 1's best is never worse than the producer's size");
  assert.ok(slow.eco.minOut >= slow.eco.borrow + TIP + FEE + MIN_PROFIT, "the floor holds at the size built");
  for (const [cand, cfg] of [[candidate({ producer: undefined }), {}], [candidate(), { resizeBorrow: false }]]) {
    const { built, quotes, eco } = await buildPlan({ cand, cfg });
    assert.equal(built.sizing.reason, "RESIZE_NOT_APPLICABLE");
    assert.equal(eco.borrow, PRODUCER_BORROW);
    assert.equal(quotes, 2, "exactly the two legs, as before");
  }
  // A malformed range keeps the producer's size instead of refusing the plan.
  const bad = await buildPlan({ cand: candidate({ producer: { borrowRange: { min: "x", max: 1n, step: 1n } } }) });
  assert.match(bad.built.sizing.reason, /^RESIZE_RANGE_INVALID/);
  assert.equal(bad.eco.borrow, PRODUCER_BORROW);
});

test("the 50 SOL cap and live KLend liquidity bound the re-size; a tip above maxTipShareBps x surplus makes a size infeasible", async () => {
  const linear = fakeJupiter({ impactK: null }); // net grows with size, so the search runs into the upper bound
  const tampered = await buildPlan({ jup: linear, cand: candidate({ producer: { borrowRange: { ...RANGE, max: 200n * SOL } } }) });
  assert.ok(tampered.eco.borrow <= X.RESIZE_MAX_BORROW_LAMPORTS && tampered.eco.borrow > 45n * SOL, `borrow ${tampered.eco.borrow}`);
  assert.equal(X.RESIZE_MAX_BORROW_LAMPORTS, 50n * SOL);
  const lowerCfg = await buildPlan({ jup: linear, cfg: { maxBorrowLamports: 30n * SOL } });
  assert.ok(lowerCfg.eco.borrow <= 30n * SOL);
  const shortLiquidity = await buildPlan({
    jup: linear,
    cfg: { klendFlashFeeReader: liquidityReader(20n * SOL) },
  });
  assert.ok(shortLiquidity.eco.borrow <= 20n * SOL && shortLiquidity.eco.borrow > 15n * SOL, `borrow ${shortLiquidity.eco.borrow}`);
  // Tip share (#748): a 0.5 SOL tip needs surplus >= 0.5 / 0.75 SOL; at 100 bp edge only sizes above ~95 SOL get there,
  // all beyond the cap, so no re-size is feasible and the producer's size is kept (the build then refuses on its floor).
  const greedy = candidate({ jito: { optimalTipLamports: 500_000_000n } });
  const net = createFakeSolanaNetwork({ jupiter: linear });
  const plan = X.resolveSolExecution(greedy, { rpc: null, jupiter: X.createJupiterSwapClient({ baseUrl: FAKE_JUPITER_BASE, fetchImpl: net.fetch }),
    klendWsol: X.readKlendWsolReserveConfig(ENV), cfg: { minProfitLamports: MIN_PROFIT, flashFeeBps: "0", slippageBps: 30n, klendFlashFeeReader: liquidityReader() } });
  await assert.rejects(plan.build({ payer: PAYER, tipAccount: S.JITO_TIP_ACCOUNTS[0] }), { code: "PROFIT_FLOOR_UNREACHABLE" });
});

test("snapshot fee reader reports live KLend liquidity; MarginFi stays refused as a flash source", async () => {
  const reserve = pubkeyFor("klend-wsol-reserve");
  const doc = { schema: POOL_SNAPSHOT_SCHEMA, asOfMs: 1_000, slot: 100,
    kaminoWsolReserve: { address: reserve, lendingMarket: X.KAMINO_MAIN_MARKET, flashLoanFeeSf: "0", slot: 100, availableLiquidityLamports: "12000000000" } };
  const reader = createSnapshotKlendFlashFeeReader({ latestSnapshot: () => doc, maxAgeMs: 2_000, nowFn: () => 1_000 });
  assert.equal((await reader({ reserve })).availableLiquidityLamports, 12n * SOL);
  // #766 P1-1c: present but malformed liquidity refuses (fail closed); absent = no live bound (and no re-size).
  doc.kaminoWsolReserve.availableLiquidityLamports = "-1";
  await assert.rejects(reader({ reserve }), { code: "KLEND_LIQUIDITY_TELEMETRY_INVALID" });
  delete doc.kaminoWsolReserve.availableLiquidityLamports;
  assert.equal((await reader({ reserve })).availableLiquidityLamports, null);
  const mfi = X.resolveSolExecution({ kind: "LIQ", obligationId: "o1", jito: { optimalTipLamports: 25_000n }, execution: { flashProvider: "marginfi" } },
    { cfg: { minProfitLamports: MIN_PROFIT, flashFeeBps: "0" } });
  assert.equal(mfi.ok, false);
  assert.match(mfi.reason, /^PROFIT_FLOOR_UNCOMPUTABLE: marginfi/);
});

test("armed cycle on the fake network: the re-sized bundle simulates, passes the net-balance guard and is sent", async (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w68-resize-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const net = createFakeSolanaNetwork({
    jupiter: fakeJupiter({ impactK: 7_000_000_000_000n }),
    simulate: (ctx) => {
      const keys = ctx.tx.message.staticAccountKeys;
      const ixs = ctx.tx.message.compiledInstructions.map((c) => ({ programId: keys[c.programIdIndex], data: c.data }));
      const { borrow, out } = economics(ixs);
      const tipPaid = ctx.tx.message.compiledInstructions.at(-1).data.readBigUInt64LE(4);
      const post = new Map(ctx.pre);
      post.set(PAYER, { ...ctx.pre.get(PAYER), lamports: ctx.pre.get(PAYER).lamports - tipPaid - FEE });
      const wsol = ctx.pre.get(WSOL_ATA).data.readBigUInt64LE(64);
      post.set(WSOL_ATA, { lamports: 2_039_280n, owner: S.SPL_TOKEN_PROGRAM_ID, data: tokenAccountData({ mint: S.WSOL_MINT, owner: PAYER, amount: wsol + out - borrow }) });
      return { post, unitsConsumed: 300_000 };
    },
  });
  net.setAccount(PAYER, { lamports: 5n * SOL });
  net.setAccount(WSOL_ATA, { lamports: 2_039_280n, owner: S.SPL_TOKEN_PROGRAM_ID, data: tokenAccountData({ mint: S.WSOL_MINT, owner: PAYER, amount: 2n * SOL }) });
  const env = {
    SOL_JITO_LIVE_ARMED: "1", APEX_SOL_PRIVATE_KEY: JSON.stringify([...SEED, ...SIGNER.publicKeyBytes]),
    SOL_RPC_PRIMARY_URL: FAKE_RPC_URL, SOL_RPC_FALLBACK_URL: FAKE_FALLBACK_RPC_URL,
    SOL_JITO_BLOCK_ENGINE_REGIONS: "frankfurt", SOL_JITO_JUPITER_API_URL: FAKE_JUPITER_BASE, SOL_JITO_KLEND_FLASH_FEE_BPS: "0", SOL_JITO_LIVE_SLIPPAGE_BPS: "30", ...ENV,
  };
  const rt = await X.createSolLiveRuntime({ env, cfg: loadRunnerConfig({ SOL_JITO_LIVE_ARMED: "0" }, { stateDir: dir }), fetchImpl: net.fetch, signerLockDir: dir, haltPaths: [],
    klendFlashFeeReader: liquidityReader() });
  t.after(() => rt.release());
  const res = await rt.runCycle({ candidates: [candidate()], jitoConfig: { minProfitLamports: MIN_PROFIT, microLamportsPerCu: 0n } });
  assert.equal(res.results[0].status, "SENT", JSON.stringify(res.results[0]));
  const tx = S.decodeV0Transaction(net.calls.sentBundles[0].txs[0]);
  const sent = economics(tx.message.compiledInstructions.map((c) => ({ programId: tx.message.staticAccountKeys[c.programIdIndex], data: c.data })));
  assert.ok(sent.borrow > 20n * SOL && sent.borrow <= 30n * SOL, `sent borrow ${sent.borrow}`);
  assert.ok(sent.minOut >= sent.borrow + TIP + FEE + MIN_PROFIT, "on-chain floor at the re-sized borrow");
});
