// W67 (lane-b) R-219 / R-222 / GPTBLIND-10: on-chain profit floor on the final swap, payer token accounts never
// decrease, the transaction fee is charged once. Throwaway keypairs and the in-memory fake network only.

import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import * as S from "../../sol_live_tx_signer.mjs";
import * as X from "../../sol_live_executor.mjs";
import { loadRunnerConfig } from "../../sol_jito_runner.mjs";
import { FAKE_FALLBACK_RPC_URL, FAKE_JUPITER_BASE, FAKE_RPC_URL, createFakeSolanaNetwork, pubkeyFor, tokenAccountData } from "../helpers/fake_solana_network.mjs";

const SEED = crypto.createHash("sha256").update("w67-profit-floor-throwaway-seed").digest();
const SIGNER = S.solanaSignerFromSeed(SEED);
const PAYER = SIGNER.publicKey;
const WSOL_ATA = S.getAssociatedTokenAddress({ owner: PAYER, mint: S.WSOL_MINT });
const JITOSOL = "J1toso1uCk3RLmjorhTtrVwY9HJ7X8V9yYac6Y7kGCPn";
const LST_ATA = S.getAssociatedTokenAddress({ owner: PAYER, mint: JITOSOL });
const POOL = pubkeyFor("w67-orca-jitosol-pool");
const SOL = 1_000_000_000n;
const BORROW = 200n * SOL;
const FEE = 5_000n;
const MIN_PROFIT = 50_000n;

function tmp(t) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w67-floor-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return dir;
}
const tokenAcct = (mint, amount, owner = PAYER) => ({ lamports: 2_039_280n, owner: S.SPL_TOKEN_PROGRAM_ID, data: tokenAccountData({ mint, owner, amount }) });
const amountOf = (acct) => acct.data.readBigUInt64LE(64);

/** Fake Jupiter with the audit's R2 ExactIn semantics, emitting the real v6 `route` layout from the posted quote. */
function fakeJupiter(edgeBp, quotes) {
  const ro = (pubkey) => ({ pubkey, isSigner: false, isWritable: false });
  return {
    quote(q) {
      const amount = BigInt(q.amount);
      const out = q.inputMint === S.WSOL_MINT ? amount : (amount * (10_000n + edgeBp)) / 10_000n;
      const r = { inputMint: q.inputMint, outputMint: q.outputMint, inAmount: String(amount), outAmount: String(out), swapMode: "ExactIn", platformFee: null,
        contextSlot: 310_000_100, // Jupiter's priced-at slot (W68 #766: required on 2-hop legs)
        otherAmountThreshold: String((out * (10_000n - BigInt(q.slippageBps))) / 10_000n), slippageBps: Number(q.slippageBps),
        routePlan: [{ swapInfo: { ammKey: POOL, label: "Whirlpool", inputMint: q.inputMint, outputMint: q.outputMint }, percent: 100 }] };
      quotes.push(r);
      return r;
    },
    swapInstructions({ quoteResponse: q }) {
      const tail = Buffer.alloc(19);
      tail.writeBigUInt64LE(BigInt(q.inAmount), 0);
      tail.writeBigUInt64LE(BigInt(q.outAmount), 8);
      tail.writeUInt16LE(q.slippageBps, 16);
      const ata = (mint) => S.getAssociatedTokenAddress({ owner: PAYER, mint });
      const accounts = [ro(S.SPL_TOKEN_PROGRAM_ID), { pubkey: PAYER, isSigner: true, isWritable: false }, { pubkey: ata(q.inputMint), isSigner: false, isWritable: true },
        { pubkey: ata(q.outputMint), isSigner: false, isWritable: true }, ro(S.JUPITER_V6_PROGRAM_ID), ro(q.outputMint), ro(S.JUPITER_V6_PROGRAM_ID),
        ro(pubkeyFor("w67-jup-event-authority")), ro(S.JUPITER_V6_PROGRAM_ID), { pubkey: POOL, isSigner: false, isWritable: true }];
      const data = Buffer.concat([S.anchorDiscriminator("route"), Buffer.from([1, 0, 0, 0, 17, 1, 100, 0, 1]), tail]).toString("base64");
      return { swapInstruction: { programId: S.JUPITER_V6_PROGRAM_ID, accounts, data }, setupInstructions: [], addressLookupTableAddresses: [] };
    },
  };
}

/** One armed runCycle on the fake mainnet: legs fill at their quotes in simulation; 2 SOL of retained WSOL profits. */
async function cycle(t, { edgeBp, tip, envExtra = {}, lstPre = null, lstDrain = 0n }) {
  const quotes = [];
  const net = createFakeSolanaNetwork({
    jupiter: fakeJupiter(edgeBp, quotes),
    simulate: (ctx) => {
      const [q1, q2] = quotes.slice(-2);
      const post = new Map(ctx.pre);
      const tipPaid = ctx.tx.message.compiledInstructions.at(-1).data.readBigUInt64LE(4);
      post.set(PAYER, { ...ctx.pre.get(PAYER), lamports: ctx.pre.get(PAYER).lamports - tipPaid - FEE }); // fee debited once, as Agave does
      post.set(WSOL_ATA, tokenAcct(S.WSOL_MINT, amountOf(ctx.pre.get(WSOL_ATA)) + BigInt(q2.outAmount) - BORROW));
      const lst = ctx.pre.get(LST_ATA) ? amountOf(ctx.pre.get(LST_ATA)) : 0n;
      if (ctx.pre.has(LST_ATA)) post.set(LST_ATA, tokenAcct(JITOSOL, lst + BigInt(q1.outAmount) - BigInt(q2.inAmount) - lstDrain));
      return { post, unitsConsumed: 300_000 };
    },
  });
  net.setAccount(PAYER, { lamports: 5n * SOL });
  net.setAccount(WSOL_ATA, tokenAcct(S.WSOL_MINT, 2n * SOL));
  if (lstPre !== null) net.setAccount(LST_ATA, tokenAcct(JITOSOL, lstPre));
  const env = {
    SOL_JITO_LIVE_ARMED: "1",
    APEX_SOL_PRIVATE_KEY: JSON.stringify([...SEED, ...SIGNER.publicKeyBytes]),
    SOL_RPC_PRIMARY_URL: FAKE_RPC_URL,
    SOL_RPC_FALLBACK_URL: FAKE_FALLBACK_RPC_URL,
    SOL_JITO_BLOCK_ENGINE_REGIONS: "frankfurt",
    SOL_JITO_JUPITER_API_URL: FAKE_JUPITER_BASE,
    SOL_JITO_KLEND_LENDING_MARKET_AUTHORITY: pubkeyFor("klend-lma"),
    SOL_JITO_KLEND_WSOL_RESERVE: pubkeyFor("klend-wsol-reserve"),
    SOL_JITO_KLEND_WSOL_LIQUIDITY_SUPPLY: pubkeyFor("klend-wsol-supply"),
    SOL_JITO_KLEND_WSOL_FEE_RECEIVER: pubkeyFor("klend-wsol-fee"),
    SOL_JITO_KLEND_FLASH_FEE_BPS: "0",
    SOL_JITO_LIVE_SLIPPAGE_BPS: "30",
    ...envExtra,
  };
  const rt = await X.createSolLiveRuntime({ env, cfg: loadRunnerConfig({ SOL_JITO_LIVE_ARMED: "0" }, { stateDir: tmp(t) }), fetchImpl: net.fetch, signerLockDir: tmp(t), haltPaths: [] });
  t.after(() => rt.release());
  const cand = { kind: "SOL_LST_CLMM_ARB", opportunityId: `w67-${edgeBp}-${tip}`, executable: true, lstMint: JITOSOL, dexVenue: "orca_whirlpool",
    direction: "CLMM_BUY_LST_SANCTUM_UNSTAKE", borrowSolLamports: BORROW, netProfitLamports: 1n, jito: { optimalTipLamports: tip } };
  const res = await rt.runCycle({ candidates: [cand], jitoConfig: { minProfitLamports: MIN_PROFIT, microLamportsPerCu: 0n } });
  return { r: res.results[0], net };
}

/** On-chain minimum WSOL out of the last Jupiter instruction in the SENT transaction's own bytes. */
function sentFinalSwapMinOut(net) {
  const tx = S.decodeV0Transaction(net.calls.sentBundles[0].txs[0]);
  const ix = tx.message.compiledInstructions.filter((c) => tx.message.staticAccountKeys[c.programIdIndex] === S.JUPITER_V6_PROGRAM_ID).at(-1);
  const d = Buffer.from(ix.data);
  const t = d.length - 19;
  return (d.readBigUInt64LE(t + 8) * (10_000n - BigInt(d.readUInt16LE(t + 16)))) / 10_000n;
}

test("R-219: the audit's losing bundles (200 SOL borrow, 30 bps) now carry a final-swap minimum-out >= repay + tip + fee + min profit", async (t) => {
  // R2 rows: 65 bps gap with a large tip, and the small-tip 35 / 50 bps rows. W68 #766 P1-3: the audit's 0.65 SOL tip is 93 %
  // of that bundle's ~0.696 SOL surplus, above the #748 75 % tip-share cap, so it is now refused at build; the floor property
  // is checked with a 0.5 SOL tip (72 %) instead.
  const overTipped = await cycle(t, { edgeBp: 65n, tip: 650_000_000n });
  assert.equal(overTipped.r.status, "REFUSED");
  assert.deepEqual([overTipped.r.stage, overTipped.r.reason], ["build", "TIP_SHARE_EXCEEDS_CAP"]);
  assert.equal(overTipped.net.calls.sentBundles.length, 0);
  for (const [edgeBp, tip] of [[65n, 500_000_000n], [35n, 60_000n], [50n, 60_000n]]) {
    const { r, net } = await cycle(t, { edgeBp, tip });
    assert.equal(r.status, "SENT", JSON.stringify(r));
    const minOut = sentFinalSwapMinOut(net);
    const required = BORROW + tip + FEE + MIN_PROFIT;
    assert.ok(minOut >= required, `edge ${edgeBp}: on-chain minimum-out ${minOut} must cover ${required}`);
    // Worst landing (leg 2 fills at its on-chain minimum) can no longer lose money: it reverts instead.
    assert.ok(minOut - BORROW - tip - FEE >= MIN_PROFIT);
    const leg2Body = net.calls.jupiter.filter((c) => c.path.endsWith("/swap-instructions")).at(-1).body;
    assert.equal(leg2Body.useSharedAccounts, false, "the final leg asks for the decodable `route` entrypoint");
  }
});

test("R-219: a gap that cannot cover the floor is refused before signing; an unset flash fee refuses (never guessed)", async (t) => {
  let { r, net } = await cycle(t, { edgeBp: 20n, tip: 60_000n });
  assert.equal(r.status, "REFUSED");
  assert.equal(r.stage, "build");
  assert.equal(r.reason, "PROFIT_FLOOR_UNREACHABLE");
  assert.equal(r.txSignature, null, "nothing was signed");
  assert.equal(net.calls.sentBundles.length, 0);
  ({ r, net } = await cycle(t, { edgeBp: 65n, tip: 650_000_000n, envExtra: { SOL_JITO_KLEND_FLASH_FEE_BPS: undefined } }));
  assert.equal(r.status, "SKIPPED");
  assert.match(r.reason, /^PROFIT_FLOOR_UNCOMPUTABLE/);
  assert.equal(net.calls.rpc.filter((c) => c.method === "simulateTransaction").length, 0);
  assert.equal(net.calls.sentBundles.length, 0);
});

test("R-222: a plan that lowers a payer token account (LST inventory) is refused even when the WSOL net shows profit", async (t) => {
  const { r, net } = await cycle(t, { edgeBp: 65n, tip: 500_000_000n, lstPre: 5n * SOL, lstDrain: SOL });
  assert.equal(r.status, "REFUSED");
  assert.equal(r.stage, "guard");
  assert.match(r.reason, /^PAYER_TOKEN_DECREASE/);
  assert.equal(net.calls.sentBundles.length, 0);
});

const snap = (lamports) => ({ lamports, owner: S.SYSTEM_PROGRAM_ID, data: Buffer.alloc(0) });
const guardArgs = ({ wsolPre, wsolPost, extra = [], instructions = [] }) => ({
  addresses: [PAYER, WSOL_ATA, ...extra.map((e) => e.key)],
  pre: [snap(5n * SOL), tokenAcct(S.WSOL_MINT, wsolPre), ...extra.map((e) => e.pre)],
  post: [snap(5n * SOL - 25_000n - FEE), tokenAcct(S.WSOL_MINT, wsolPost), ...extra.map((e) => e.post)],
  signed: { analysis: { priorityFeeLamports: 0n } },
  plan: { instructions },
});

test("GPTBLIND-10: the simulated post-state already carries the fee, so the guard charges it once", () => {
  const guard = X.flashArbNetBalanceGuard({ payer: PAYER, wsolAta: WSOL_ATA, minProfitLamports: MIN_PROFIT });
  const v = guard(guardArgs({ wsolPre: SOL, wsolPost: SOL + 25_000n + FEE + MIN_PROFIT }));
  assert.equal(v.ok, true, v.reason);
  assert.equal(v.summary.netLamports, MIN_PROFIT.toString());
  assert.equal(guard(guardArgs({ wsolPre: SOL, wsolPost: SOL + 25_000n + FEE + MIN_PROFIT - 1n })).ok, false);
  assert.equal(guard({ ...guardArgs({ wsolPre: SOL, wsolPost: 2n * SOL }), plan: undefined }).reason, "GUARD_PLAN_MISSING");
});

test("R-222 guard: unwatched writable accounts, closed accounts and new delegates on payer token accounts are refused", () => {
  const guard = X.flashArbNetBalanceGuard({ payer: PAYER, wsolAta: WSOL_ATA, minProfitLamports: MIN_PROFIT });
  const base = { wsolPre: SOL, wsolPost: 2n * SOL };
  const ix = (pubkey) => ({ programId: S.ORCA_WHIRLPOOL_PROGRAM_ID, keys: [{ pubkey, isSigner: false, isWritable: true }], data: Buffer.alloc(0) });
  assert.match(guard(guardArgs({ ...base, instructions: [ix(LST_ATA)] })).reason, /^GUARD_WRITABLE_UNWATCHED/);
  const lst = (post) => [{ key: LST_ATA, pre: tokenAcct(JITOSOL, SOL), post }];
  assert.match(guard(guardArgs({ ...base, extra: lst(null), instructions: [ix(LST_ATA)] })).reason, /^PAYER_TOKEN_ACCOUNT_LOST/);
  assert.match(guard(guardArgs({ ...base, extra: lst(tokenAcct(JITOSOL, SOL, pubkeyFor("w67-thief"))) })).reason, /^PAYER_TOKEN_ACCOUNT_LOST/);
  const delegated = tokenAcct(JITOSOL, SOL);
  delegated.data.writeUInt32LE(1, 72);
  S.decodePubkey(pubkeyFor("w67-thief")).copy(delegated.data, 76);
  assert.match(guard(guardArgs({ ...base, extra: lst(delegated) })).reason, /^PAYER_TOKEN_AUTHORITY_CHANGED/);
  assert.equal(guard(guardArgs({ ...base, extra: lst(tokenAcct(JITOSOL, SOL + 1n)), instructions: [ix(LST_ATA)] })).ok, true);
  // A foreign account (not payer-owned) is watched but cannot be policed as a payer holding.
  assert.equal(guard(guardArgs({ ...base, extra: [{ key: POOL, pre: tokenAcct(JITOSOL, SOL, POOL), post: tokenAcct(JITOSOL, 0n, POOL) }] })).ok, true);
});

test("R-219 signer: only a decodable exact-in final swap into the payer's WSOL account meets the floor", () => {
  const klend = { lendingMarket: X.KAMINO_MAIN_MARKET, lendingMarketAuthority: pubkeyFor("klend-lma"), reserve: pubkeyFor("klend-wsol-reserve"), reserveLiquidityMint: S.WSOL_MINT,
    reserveLiquiditySupply: pubkeyFor("klend-wsol-supply"), reserveLiquidityFeeReceiver: pubkeyFor("klend-wsol-fee"), userLiquidity: WSOL_ATA };
  const orca = (minOut, { amount = BORROW, exactIn = 1, aToB = 0, src = LST_ATA, out = WSOL_ATA } = {}) => {
    const args = Buffer.alloc(34);
    args.writeBigUInt64LE(amount, 0);
    args.writeBigUInt64LE(minOut, 8);
    args[32] = exactIn;
    args[33] = aToB;
    const k = [S.SPL_TOKEN_PROGRAM_ID, PAYER, POOL, aToB ? src : out, pubkeyFor("va"), aToB ? out : src, pubkeyFor("vb")];
    return { programId: S.ORCA_WHIRLPOOL_PROGRAM_ID, keys: k.map((pubkey, i) => ({ pubkey, isSigner: i === 1, isWritable: i >= 2 })), data: Buffer.concat([S.anchorDiscriminator("swap"), args]) };
  };
  const leg1 = orca(BORROW, { amount: BORROW, aToB: 1, src: WSOL_ATA, out: LST_ATA });
  const arb = (middle) => S.composeFlashArbInstructions({ payer: PAYER, computeUnitLimit: 600_000n, flashProvider: "klend", borrowLamports: BORROW, klend,
    middleInstructions: middle, tip: { account: S.JITO_TIP_ACCOUNTS[0], lamports: 25_000n } });
  const need = BORROW + 25_000n + FEE + MIN_PROFIT;
  const code = (fn) => { try { fn(); return "OK"; } catch (err) { return err.code; } };
  const floor = (middle) => code(() => S.assertFlashArbProfitFloor(arb(middle), { payer: PAYER, requiredOutLamports: need }));
  assert.equal(floor([leg1, orca(need)]), "OK");
  assert.equal(floor([leg1, orca(need, { aToB: 1 })]), "OK");
  assert.equal(floor([leg1, orca(need - 1n)]), "PROFIT_FLOOR_NOT_MET");
  assert.equal(floor([leg1, orca(need, { exactIn: 0 })]), "PROFIT_FLOOR_UNVERIFIABLE");
  assert.equal(floor([leg1, orca(need, { out: S.getAssociatedTokenAddress({ owner: pubkeyFor("w67-thief"), mint: S.WSOL_MINT }) })]), "PROFIT_FLOOR_UNVERIFIABLE");
  const lendingLast = { programId: S.SAVE_PROGRAM_ID, keys: [{ pubkey: POOL, isSigner: false, isWritable: true }], data: Buffer.from([1]) };
  assert.equal(floor([leg1, orca(need), lendingLast]), "PROFIT_FLOOR_UNVERIFIABLE");
  assert.equal(floor([orca(2n * BORROW, { amount: BORROW, aToB: 1, src: WSOL_ATA, out: LST_ATA }), orca(need), orca(1n)]), "PROFIT_FLOOR_NOT_MET", "only the LAST swap counts");
  // Upstream MarginFi plans cannot express the repaid asset in lamports: refused, never signed.
  const mfi = X.resolveSolExecution({ kind: "LIQ", obligationId: "o1", jito: { optimalTipLamports: 25_000n }, execution: { flashProvider: "marginfi" } },
    { cfg: { minProfitLamports: MIN_PROFIT, flashFeeBps: "0" } });
  assert.match(mfi.reason, /^PROFIT_FLOOR_UNCOMPUTABLE/);
});
